from urllib.parse import urlparse, unquote
from typing import TypedDict, Optional, Dict
import asyncio
import io
import os
import re
import unicodedata
import magic
from PIL import Image
from .request_cli import make_request

# Decompression-bomb hardening:
#   - MAX_ICON_BYTES caps the byte stream we hand to PIL. Icons that
#     exceed this are almost certainly not icons.
#   - PIL's MAX_IMAGE_PIXELS gate protects against payloads with a small
#     compressed footprint but enormous declared dimensions (the classic
#     "PNG bomb"). 25 MP is generous for any real-world icon/avatar (a
#     5000×5000 image is already absurd in this context) while keeping
#     well below PIL's default of ~89 MP, which can still allocate
#     hundreds of MB during verify().
# Both gates are module-level — local context-managers around them would
# be racy in multi-threaded callers and the conservative values do not
# meaningfully restrict legitimate use of this module.
MAX_ICON_BYTES = 10 * 1024 * 1024  # 10 MB
Image.MAX_IMAGE_PIXELS = 25_000_000  # 25 megapixels

# Module-level singleton: `magic.Magic(mime=True)` loads the libmagic
# database (~several MB of compiled patterns) on construction. Rebuilding
# it on every call to _detect_mime_type wastes startup work and syscall
# bandwidth. The instance is read-only at use time (only `.from_buffer`
# is called), so sharing it across threads/coroutines is safe.
_MIME_DETECTOR = magic.Magic(mime=True)


# Type definition
class IconData(TypedDict):
    data: bytes
    size: int
    mimetype: str
    name: str

# MIME types mapping
MIME_TO_EXT: Dict[str, str] = {
    'image/jpeg': '.jpg',
    'image/png': '.png',
    'image/gif': '.gif',
    'image/webp': '.webp',
    'image/svg+xml': '.svg',
    'image/x-icon': '.ico',
    'image/vnd.microsoft.icon': '.ico',
}

async def download_icon(url: str, filename: Optional[str] = None) -> Optional[IconData]:
    """
    Download and validate an image from a URL.
    
    Args:
        url: Target image URL
        filename: Optional custom filename. Not a path: of "icons/a.png" the name is "a.png"
        
    Returns:
        IconData object or None if download/validation fails. Its `name` is always
        one file name, that can be saved in a folder: no path, no control
        characters, 255 bytes at most, "icon" and the extension if nothing is left. The extension is
        that of the image, or the one of the filename for a type not in MIME_TO_EXT
    """
    if not url:
        return None
        
    # Process filename
    if not filename:
        filename = _extract_filename(url)
        
    if any(term in filename.lower() for term in ['unknown', 'missing']):
        return None
        
    # Fetch image data
    # An oversized body is refused while it arrives, before PIL sees it.
    response = await make_request(url, max_attempt=3, add_user_agent=True,
                                  max_body_bytes=MAX_ICON_BYTES)
    if not response:
        return None

    file_buffer = response.content

    mime_type = _detect_mime_type(file_buffer)

    if not mime_type:
        return None

    if not verify_image(file_buffer, mime_type):
        return None
        
    return {
        "data": file_buffer,
        "size": len(file_buffer),
        "mimetype": mime_type,
        "name": _file_name(filename, mime_type),
    }

def _extract_filename(url: str) -> str:
    """Extract filename from URL path. Returns "" when the URL has no path
    component (e.g. "https://host/" or "https://host"); the caller treats
    "" as missing-filename and skips downstream filename validation."""
    parsed_url = urlparse(url)
    path_components = parsed_url.path.split('/')
    filename = next((comp for comp in reversed(path_components) if comp), "")
    return unquote(filename)

def _file_name(filename: str, mime_type: str) -> str:
    """One file name, of 255 bytes at most, with the extension of the image."""
    last = next((part for part in reversed(re.split(r"[/\\]", filename)) if part), "")
    # Cc are the control characters; Cs the surrogates, that no file system can encode.
    name = "".join(char for char in last if unicodedata.category(char) not in ("Cc", "Cs"))
    if mime_type in MIME_TO_EXT:
        base_name, extension = name.rsplit('.', 1)[0], MIME_TO_EXT[mime_type]
    else:
        base_name, extension = os.path.splitext(name)
    base_name = base_name if base_name.strip(".") else "icon"
    return _first_bytes(_first_bytes(base_name, 255 - len(extension.encode())) + extension, 255)

def _first_bytes(text: str, most: int) -> str:
    """The characters that are whole in the first `most` bytes."""
    return text.encode()[:max(most, 0)].decode(errors="ignore")

def _detect_mime_type(data: bytes) -> Optional[str]:
    """Detect MIME type from file content via the module-level singleton."""
    return _MIME_DETECTOR.from_buffer(data)

def verify_image(data: bytes, mime_type: str) -> bool:
    """Verify image data integrity."""
    if not mime_type.startswith('image/'):
        return False
        
    try:
        # SVG validation (basic XML check)
        if mime_type == 'image/svg+xml':
            return b'<svg' in data and b'</svg>' in data
            
        # Standard image validation through PIL
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        return True
    except Exception:
        return False
        
        
        
if __name__ == "__main__":
    url = "https://pbs.twimg.com/profile_images/1899026397915488256/mc-jPC-w.jpg"
    icon_data = asyncio.run(download_icon(url))
    if icon_data:
        print(f"Downloaded: {icon_data['name']}")
        print(f"MIME type: {icon_data['mimetype']}")
        print(f"Size: {icon_data['size']} bytes")
        
        # Display image if it's a standard format (not SVG)
        if icon_data['mimetype'] != 'image/svg+xml':
            try:
                img = Image.open(io.BytesIO(icon_data['data']))
                print(f"Image dimensions: {img.size}")
                img.show()
                print("Image displayed!")
            except Exception as e:
                print(f"Could not display image: {e}")
        else:
            print("SVG image downloaded (cannot display with PIL)")