"""
Make a safe demo.

This draws a fake shop page twice. The second page has three planted bugs:
1. The price changes.
2. The buy button moves and changes colour.
3. The free delivery message disappears.

Then it runs the real detector on those two pictures.
No real website, no camera, and no internet are used.
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from visual_qa_detector import save_report

HERE = Path(__file__).resolve().parent
DEMO = HERE / "demo"


def font(size: int, bold: bool = False):
    """Use a normal Windows or Linux font when it is there."""
    names = [
        "arialbd.ttf" if bold else "arial.ttf",
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
    ]
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def draw_shop(broken: bool) -> Image.Image:
    image = Image.new("RGB", (1000, 640), "#f3f5f9")
    draw = ImageDraw.Draw(image)

    # Top bar
    draw.rectangle((0, 0, 1000, 78), fill="#111827")
    draw.text((42, 20), "HARRY'S TECH SHOP", font=font(30, True), fill="white")
    draw.text((760, 27), "Home    Basket", font=font(20), fill="#d1d5db")

    # Main white card
    draw.rounded_rectangle((42, 112, 958, 592), radius=24, fill="white")

    # Fake laptop picture
    draw.rounded_rectangle((82, 170, 452, 408), radius=18, fill="#dbeafe")
    draw.rounded_rectangle((132, 205, 402, 365), radius=10, fill="#111827")
    draw.rectangle((150, 223, 384, 347), fill="#38bdf8")
    draw.polygon([(112, 392), (422, 392), (452, 418), (82, 418)], fill="#9ca3af")
    draw.ellipse((238, 258, 296, 316), fill="white")

    # Product words
    draw.text((510, 160), "Everyday Laptop", font=font(40, True), fill="#111827")
    draw.text((510, 222), "Fast enough for work,", font=font(23), fill="#4b5563")
    draw.text((510, 254), "study and Python.", font=font(23), fill="#4b5563")

    # Planted bug 1: the price changes.
    price = "£899" if broken else "£499"
    draw.text((510, 310), price, font=font(48, True), fill="#111827")

    # Planted bug 3: this message disappears in the broken page.
    if not broken:
        draw.rounded_rectangle((510, 382, 790, 430), radius=12, fill="#dcfce7")
        draw.text((532, 394), "FREE delivery tomorrow", font=font(21, True), fill="#166534")

    # Planted bug 2: the button moves down and turns red.
    if broken:
        button = (510, 500, 790, 566)
        colour = "#dc2626"
    else:
        button = (510, 462, 790, 528)
        colour = "#2563eb"
    draw.rounded_rectangle(button, radius=14, fill=colour)
    draw.text((585, button[1] + 18), "ADD TO BASKET", font=font(22, True), fill="white")

    draw.text((82, 540), "Demo page made by Python. Not a real shop.", font=font(18), fill="#6b7280")
    return image


def main() -> None:
    DEMO.mkdir(parents=True, exist_ok=True)
    before = DEMO / "before.png"
    after = DEMO / "after.png"

    draw_shop(broken=False).save(before)
    draw_shop(broken=True).save(after)

    result, report = save_report(before, after, DEMO)
    print(f"Demo done. Changed: {result.change_percent:.2f}%")
    print(f"Changed areas found: {len(result.boxes)}")
    print(f"Open: {report}")


if __name__ == "__main__":
    main()
