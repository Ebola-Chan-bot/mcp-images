"""Render PDF pages and install PyMuPDF on demand without importing it at module load time."""

import hashlib
import importlib
import logging
import math
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

logger = logging.getLogger("image-mcp")

PYMUPDF_DOWNLOAD_SOURCES: list[tuple[str, str]] = [
    ("PyPI", "https://pypi.org"),
    ("Aliyun", "https://mirrors.aliyun.com/pypi"),
    ("USTC", "https://mirrors.ustc.edu.cn/pypi"),
    ("Tencent Cloud", "https://mirrors.cloud.tencent.com/pypi"),
    ("Huawei Cloud", "https://repo.huaweicloud.com/repository/pypi"),
    ("Tsinghua", "https://pypi.tuna.tsinghua.edu.cn"),
]
_pymupdf_thread_lock = threading.Lock()
_pymupdf_ready = False
_fitz = None


def _select_compatible_wheel(files: list[dict], exact_version: str | None = None) -> dict | None:
    """Select a wheel compatible with this interpreter and platform; never fall back to an incompatible wheel."""
    from packaging.tags import sys_tags
    from packaging.utils import parse_wheel_filename
    from packaging.version import Version

    tag_priority = {tag: index for index, tag in enumerate(sys_tags())}
    candidates: list[tuple[int, dict]] = []
    for file in files:
        filename = file.get("filename", "")
        if file.get("packagetype", "bdist_wheel") != "bdist_wheel" or not file.get("url"):
            continue
        try:
            _, version, _, wheel_tags = parse_wheel_filename(filename)
            if exact_version is not None:
                if version != Version(exact_version):
                    continue
            elif not Version("1.24") <= version < Version("1.27"):
                continue
        except Exception:
            continue
        matches = [tag_priority[tag] for tag in wheel_tags if tag in tag_priority]
        if not matches:
            continue
        digest = (file.get("digests") or {}).get("sha256", "")
        candidates.append((min(matches), {
            "url": file["url"],
            "size": file.get("size", 0),
            "filename": filename,
            "sha256": digest,
        }))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def _query_source_wheel_info(
    source_name: str,
    root_url: str,
    package: str = "pymupdf",
    exact_version: str | None = None,
    timeout_seconds: float = 8,
) -> dict | None:
    """Query one source for wheel metadata, using the JSON API first and the simple index as a fallback."""
    import json
    import re
    from html import unescape
    from urllib.parse import parse_qs, unquote, urljoin, urlparse
    from urllib.request import Request, urlopen

    from packaging.tags import sys_tags
    from packaging.utils import parse_wheel_filename
    from packaging.version import Version

    headers = {"User-Agent": "pip/24.0"}
    json_url = f"{root_url}/pypi/{package}/{exact_version}/json" if exact_version else f"{root_url}/pypi/{package}/json"
    try:
        with urlopen(Request(json_url, headers=headers), timeout=timeout_seconds) as response:
            data = json.loads(response.read().decode())
        selected = _select_compatible_wheel(data.get("urls", []), exact_version)
        if selected:
            selected["source"] = source_name
            return selected
    except Exception:
        pass

    try:
        simple_url = f"{root_url}/simple/{package}/"
        with urlopen(Request(simple_url, headers=headers), timeout=timeout_seconds) as response:
            page = response.read().decode("utf-8", errors="replace")
        compatible_tags = set(sys_tags())
        links = re.findall(r'href=["\']([^"\']+)["\']', page, re.IGNORECASE)
        for link in reversed(links):
            link = unescape(link)
            path = urlparse(link).path
            filename = unquote(path.rsplit("/", 1)[-1])
            if not filename.endswith(".whl"):
                continue
            try:
                _, version, _, wheel_tags = parse_wheel_filename(filename)
                if exact_version is not None:
                    if version != Version(exact_version):
                        continue
                elif not Version("1.24") <= version < Version("1.27"):
                    continue
            except Exception:
                continue
            if not wheel_tags.intersection(compatible_tags):
                continue
            digest = parse_qs(urlparse(link).fragment).get("sha256", [""])[0]
            return {
                "source": source_name,
                "url": urljoin(simple_url, link),
                "size": 0,
                "filename": filename,
                "sha256": digest,
            }
    except Exception:
        pass
    return None


def _download_and_verify_wheel(info: dict, target_path: str) -> int:
    """Download one wheel to disk and verify its size and SHA-256 against the source metadata."""
    try:
        import httpx
    except ImportError:
        httpx = None
    if httpx is not None:
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(None, connect=20)) as client:
            with client.stream("GET", info["url"]) as response:
                response.raise_for_status()
                with open(target_path, "wb") as file:
                    for chunk in response.iter_bytes(chunk_size=262144):
                        file.write(chunk)
    else:
        from urllib.request import Request, urlopen
        with urlopen(Request(info["url"], headers={"User-Agent": "pip/24.0"}), timeout=30) as response:
            with open(target_path, "wb") as file:
                while chunk := response.read(262144):
                    file.write(chunk)

    size = os.path.getsize(target_path)
    if info.get("size") and size != info["size"]:
        raise RuntimeError(f"wheel size mismatch: expected {info['size']}, got {size}")
    if info.get("sha256"):
        digest = hashlib.sha256()
        with open(target_path, "rb") as file:
            while chunk := file.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest().lower() != info["sha256"].lower():
            raise RuntimeError("wheel SHA-256 verification failed")
    return size


def _find_pymupdfb_requirement(wheel_path: str) -> str | None:
    """Return the pinned PyMuPDFb version from the wheel METADATA, or None when the wheel bundles MuPDF itself."""
    import re
    import zipfile

    with zipfile.ZipFile(wheel_path) as archive:
        for name in archive.namelist():
            if name.endswith(".dist-info/METADATA"):
                metadata = archive.read(name).decode("utf-8", errors="replace")
                match = re.search(r"^Requires-Dist:\s*pymupdfb\s*==\s*([0-9.]+)", metadata, re.IGNORECASE | re.MULTILINE)
                return match.group(1) if match else None
    return None


def _source_download_process_main(source_name: str, root_url: str, subdirectory: str, directory: str, result_queue) -> None:
    """Query metadata and download in a dedicated process so slow sources can be terminated on every platform."""
    downloaded_paths: list[str] = []
    try:
        info = _query_source_wheel_info(source_name, root_url)
        if not info:
            result_queue.put({"source": source_name, "complete": False, "stage": "metadata"})
            return

        source_directory = os.path.join(directory, subdirectory)
        os.makedirs(source_directory, exist_ok=True)
        target_path = os.path.join(source_directory, info["filename"])
        downloaded_paths.append(target_path)
        size = _download_and_verify_wheel(info, target_path)

        # PyMuPDF 1.24.x splits the MuPDF shared library (mupdfcpp64.dll) into the
        # PyMuPDFb package pinned to the exact same version; it must come from the same source.
        dependency_path = None
        dependency_version = _find_pymupdfb_requirement(target_path)
        if dependency_version:
            dependency_info = _query_source_wheel_info(source_name, root_url, package="pymupdfb", exact_version=dependency_version)
            if not dependency_info:
                result_queue.put({"source": source_name, "complete": False, "stage": "dependency-metadata"})
                return
            dependency_path = os.path.join(source_directory, dependency_info["filename"])
            downloaded_paths.append(dependency_path)
            size += _download_and_verify_wheel(dependency_info, dependency_path)

        result_queue.put({
            "source": source_name,
            "path": target_path,
            "dependency_path": dependency_path,
            "size": size,
            "complete": True,
        })
    except Exception:
        for path in downloaded_paths:
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        try:
            result_queue.put({"source": source_name, "complete": False})
        except Exception:
            pass


def _race_download_wheel(directory: str, sources: list[tuple[str, str]] | None = None, timeout_seconds: float = 300) -> dict | None:
    """Return the first complete, verified wheel; do not terminate healthy racers before a winner exists."""
    import multiprocessing

    sources = sources or PYMUPDF_DOWNLOAD_SOURCES
    logger.info("Starting multi-source PyMuPDF download race: %s", ", ".join(name for name, _ in sources))
    context = multiprocessing.get_context("spawn")
    result_queue = context.Queue()
    processes = {}
    for index, (source_name, root_url) in enumerate(sources):
        subdirectory = f"src{index}"
        process = context.Process(
            target=_source_download_process_main,
            args=(source_name, root_url, subdirectory, directory, result_queue),
            daemon=True,
        )
        process.start()
        processes[process] = (source_name, subdirectory)

    winner = None
    failures = 0
    started = time.monotonic()
    try:
        while winner is None and failures < len(processes):
            remaining = timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                logger.warning("Timed out after %s seconds waiting for a PyMuPDF download winner", timeout_seconds)
                break
            try:
                message = result_queue.get(timeout=min(remaining, 1.0))
            except Exception:
                if not any(process.is_alive() for process in processes):
                    break
                continue
            if message.get("complete"):
                winner = {
                    "source": message["source"],
                    "path": message["path"],
                    "dependency_path": message["dependency_path"],
                    "size": message["size"],
                }
                logger.info("Source %s finished downloading; terminating the other racers", message["source"])
                break
            failures += 1
    finally:
        for process, (name, _) in processes.items():
            if winner is not None and name == winner["source"]:
                continue
            if process.is_alive():
                try:
                    process.terminate()
                except Exception:
                    pass
        for process, (name, _) in processes.items():
            try:
                process.join(timeout=3 if winner and name == winner["source"] else 1)
            except Exception:
                pass
        try:
            result_queue.close()
            result_queue.join_thread()
        except Exception:
            pass
        for _, (name, subdirectory) in processes.items():
            if winner is not None and name == winner["source"]:
                continue
            shutil.rmtree(os.path.join(directory, subdirectory), ignore_errors=True)

    if winner is None:
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass
    return winner


def _format_size(byte_count: int) -> str:
    if byte_count >= 1_000_000:
        return f"{byte_count / 1_000_000:.2f} MB"
    if byte_count >= 1_000:
        return f"{byte_count / 1_000:.1f} KB"
    return f"{byte_count} B"


def _mark_pymupdf_ready():
    global _pymupdf_ready, _fitz
    try:
        _fitz = importlib.import_module("pymupdf")
    except ImportError:
        _fitz = importlib.import_module("fitz")
    _pymupdf_ready = True
    return _fitz


@contextmanager
def _pymupdf_install_lock(timeout_seconds: float = 900):
    """Hold a cross-process lock in the system temporary directory; the OS releases it if the owner crashes."""
    lock_path = os.path.join(tempfile.gettempdir(), "mcp-image-pymupdf-install.lock")
    with open(lock_path, "a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        started = time.monotonic()
        logged_wait = False
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() - started > timeout_seconds:
                    raise TimeoutError(f"Timed out after {timeout_seconds} seconds waiting for the PyMuPDF install lock: {lock_path}")
                if not logged_wait:
                    logger.info("Another process is installing PyMuPDF; waiting to reuse its installation")
                    logged_wait = True
                time.sleep(0.5)
        try:
            yield
        finally:
            try:
                lock_file.seek(0)
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _select_pymupdf_install_dir() -> str:
    """Use the user site-packages directory when purelib is not writable."""
    import site
    import sysconfig

    candidates = [sysconfig.get_path("purelib"), site.getusersitepackages()]
    for directory in candidates:
        if not directory:
            continue
        try:
            os.makedirs(directory, exist_ok=True)
            probe = os.path.join(directory, f".mcp-write-test-{os.getpid()}")
            with open(probe, "w"):
                pass
            os.remove(probe)
            return directory
        except OSError:
            continue
    return sysconfig.get_path("purelib")


def _install_local_wheel(wheel_path: str) -> bool:
    """Safely extract a compatible wheel while holding the install lock and reject archive path traversal."""
    import zipfile

    target_directory = _select_pymupdf_install_dir()
    logger.info("Installing %s into %s", os.path.basename(wheel_path), target_directory)
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            for member in archive.infolist():
                if member.is_dir():
                    continue
                relative_path = PurePosixPath(member.filename)
                if relative_path.is_absolute() or ".." in relative_path.parts:
                    raise RuntimeError(f"wheel contains an unsafe path: {member.filename}")
                target_file = os.path.join(target_directory, *relative_path.parts)
                os.makedirs(os.path.dirname(target_file), exist_ok=True)
                with archive.open(member) as source, open(target_file, "wb") as target:
                    shutil.copyfileobj(source, target)
        importlib.invalidate_caches()
        if target_directory not in sys.path and os.path.isdir(target_directory):
            sys.path.insert(0, target_directory)
        logger.info("PyMuPDF installation completed")
        return True
    except Exception:
        logger.exception("Failed to extract and install PyMuPDF")
        return False


def ensure_pymupdf():
    """Install PyMuPDF on first PDF use, with thread and cross-process locks preventing duplicate installations."""
    global _pymupdf_ready
    if _pymupdf_ready:
        return _fitz
    with _pymupdf_thread_lock:
        if _pymupdf_ready:
            return _fitz
        try:
            return _mark_pymupdf_ready()
        except ImportError:
            pass
        with _pymupdf_install_lock():
            try:
                return _mark_pymupdf_ready()
            except ImportError:
                pass
            with tempfile.TemporaryDirectory(prefix="pymupdf-wheel-") as download_directory:
                winner = _race_download_wheel(download_directory)
                installed = False
                if winner:
                    logger.info("Using wheels from %s (%s)", winner["source"], _format_size(winner["size"]))
                    installed = _install_local_wheel(winner["path"])
                    if installed and winner["dependency_path"]:
                        installed = _install_local_wheel(winner["dependency_path"])
            if not installed:
                raise RuntimeError("Every source failed to download or install PyMuPDF; you can also run `pip install pymupdf` manually and retry")
            try:
                return _mark_pymupdf_ready()
            except ImportError as error:
                import sysconfig
                raise ImportError(
                    f"PyMuPDF is still not importable after installation; interpreter: {sys.executable}; purelib: {sysconfig.get_path('purelib')}"
                ) from error


def _validate_pdf_path(pdf_path: str, max_file_bytes: int) -> Path:
    if not pdf_path:
        raise ValueError("PDF file path is required")
    path = Path(pdf_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"PDF file not found: {path}")
    size = path.stat().st_size
    if size > max_file_bytes:
        raise ValueError(f"PDF file is {size} bytes, exceeding the {max_file_bytes}-byte limit")
    return path


def get_pdf_page_count(pdf_path: str, max_file_bytes: int = 50 * 1024 * 1024) -> int:
    path = _validate_pdf_path(pdf_path, max_file_bytes)
    fitz = ensure_pymupdf()
    with fitz.open(path) as document:
        return int(document.page_count)


def _normalize_crop_box(crop_box: list[int] | None, image_width: int, image_height: int) -> tuple[int, int, int, int] | None:
    """Validate a crop box in [x, y, width, height] form and clamp it to the rendered page bounds."""
    if crop_box is None:
        return None
    if len(crop_box) != 4:
        raise ValueError(f"crop_box must contain four integers [x, y, width, height], got {crop_box}")
    try:
        x, y, width, height = (int(value) for value in crop_box)
    except (TypeError, ValueError) as error:
        raise ValueError(f"crop_box must contain four integers, got {crop_box}") from error
    if width <= 0 or height <= 0:
        raise ValueError(f"crop_box width and height must be positive, got width={width}, height={height}")
    if x >= image_width or y >= image_height:
        raise ValueError(f"crop_box origin ({x}, {y}) is outside the {image_width}x{image_height} page rendering")
    x, y = max(0, x), max(0, y)
    return x, y, min(width, image_width - x), min(height, image_height - y)


def render_pdf_page(
    pdf_path: str,
    page_number: int,
    dpi: int = 150,
    max_pixels: int = 40_000_000,
    max_file_bytes: int = 50 * 1024 * 1024,
    crop_box: list[int] | None = None,
) -> bytes:
    """Render one PDF page to PNG and validate its output dimensions before allocating pixels.

    crop_box is in pixel coordinates of the full page rendered at the chosen dpi;
    out-of-bounds areas are clamped, and only the cropped region is rendered.
    """
    path = _validate_pdf_path(pdf_path, max_file_bytes)
    fitz = ensure_pymupdf()
    dpi = max(50, min(int(dpi), 1200))
    with fitz.open(path) as document:
        if page_number < 1 or page_number > document.page_count:
            raise ValueError(f"Page {page_number} is out of range; this PDF has {document.page_count} pages numbered from 1")
        page = document[page_number - 1]
        width = math.ceil(page.rect.width * dpi / 72)
        height = math.ceil(page.rect.height * dpi / 72)
        clip = None
        region_width, region_height = width, height
        if crop_box is not None:
            x, y, region_width, region_height = _normalize_crop_box(crop_box, width, height)
            points_per_pixel = 72 / dpi
            clip = fitz.Rect(
                x * points_per_pixel,
                y * points_per_pixel,
                (x + region_width) * points_per_pixel,
                (y + region_height) * points_per_pixel,
            )
        if region_width * region_height > max_pixels:
            raise ValueError(
                f"Page {page_number} rendering is {region_width}x{region_height} at {dpi} DPI, "
                f"exceeding the {max_pixels / 1_000_000:g}-megapixel limit"
            )
        return page.get_pixmap(dpi=dpi, alpha=False, clip=clip).tobytes("png")
