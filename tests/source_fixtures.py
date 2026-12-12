from datetime import UTC, datetime
from io import BytesIO

from PIL import Image, ImageDraw
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def text_pdf(text="Retry limit: 3. Timeout: 30 seconds.", pages=1):
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        stream = DecodedStreamObject()
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream.set_data(f"BT /F1 16 Tf 30 740 Td ({escaped}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def scanned_pdf(*, illegible=False):
    image = Image.new("RGB", (800, 1000), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 70, 300, 180), outline="black", width=3)
    draw.rectangle((450, 70, 740, 180), outline="black", width=3)
    draw.text((60, 100), "SERVICE A", fill="black", font_size=30)
    draw.text((470, 100), "QUEUE B", fill="black", font_size=30)
    draw.line((300, 125, 440, 125), fill="black", width=4)
    draw.polygon([(440, 125), (420, 115), (420, 135)], fill="black")
    draw.text((40, 240), "Retry limit: 3. Timeout: 30 seconds.", fill="black", font_size=27)
    if illegible:
        draw.text((40, 320), "Stop condition:", fill="black", font_size=27)
        draw.rectangle((250, 315, 730, 365), fill="#777777")
    output = BytesIO()
    fixed = datetime(2026, 11, 15, tzinfo=UTC)
    image.save(output, "PDF", creationDate=fixed.utctimetuple(), modDate=fixed.utctimetuple())
    image.close()
    return output.getvalue()


def table_pdf():
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    data = []
    for y, left, right in [
        (740, "Service", "Timeout (seconds)"),
        (700, "Service A", "30"),
        (660, "Service B", "60"),
    ]:
        for x, text in [(40, left), (270, right)]:
            escaped = text.replace("(", r"\(").replace(")", r"\)")
            data.append(f"BT /F1 16 Tf {x} {y} Td ({escaped}) Tj ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(data).encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()
