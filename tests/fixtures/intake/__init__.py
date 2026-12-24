"""Generate local panoramas without using a real location or personal media.

For the HEIC gradient, run these commands with ImageMagick and libheif tools.

    magick -size 64x32 gradient:teal-white -depth 8 -type truecolor PNG24:gradient.png
    heif-enc -e kvazaar -q 80 gradient.png -o pano_64x32.heic
"""

import io
from pathlib import Path

from PIL import Image, ImageDraw
from PIL.TiffImagePlugin import IFDRational

HEIC = Path(__file__).with_name("pano_64x32.heic")
CROP = {
    "FullPanoWidthPixels": 800,
    "FullPanoHeightPixels": 400,
    "CroppedAreaImageWidthPixels": 400,
    "CroppedAreaImageHeightPixels": 100,
    "CroppedAreaLeftPixels": 200,
    "CroppedAreaTopPixels": 100,
    "PoseHeadingDegrees": 32.5,
}


def xmp(*, elements=False, **fields):
    data = {"ProjectionType": "equirectangular", **fields}
    attrs = "".join(f' GPano:{k}="{v}"' for k, v in data.items()) if not elements else ""
    body = "".join(f"<GPano:{k}>{v}</GPano:{k}>" for k, v in data.items()) if elements else ""
    return (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        f'<rdf:Description xmlns:GPano="http://ns.google.com/photos/1.0/panorama/"{attrs}>'
        f"{body}</rdf:Description></rdf:RDF></x:xmpmeta>"
    ).encode()


def panorama(size=(400, 200), *, gps=None, metadata=None, dual=False, make=None, fmt="JPEG"):
    buf = io.BytesIO()
    image = Image.new("RGB", size, (63, 166, 219) if not dual else "black")
    if dual:
        draw = ImageDraw.Draw(image)
        for x in [0, size[0] // 2]:
            draw.ellipse((x + 4, 4, x + size[0] // 2 - 5, size[1] - 5), fill=(105, 150, 170))
    exif = Image.Exif()
    if gps is not None:

        def degrees(d, m):
            return (IFDRational(d), IFDRational(m), IFDRational(0))

        exif[0x8825] = {1: gps[0], 2: degrees(28, 36), 3: gps[1], 4: degrees(77, 12)}
    if make:
        exif[271] = make
    image.save(buf, fmt, exif=exif, xmp=metadata or b"")
    return buf.getvalue()
