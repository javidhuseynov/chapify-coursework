"""Small PDFs with visible content for demonstrations and tests.

Blank pages look the same in a preview, so demonstration documents carry a
title and a large page number on every page. The PDF is written by hand
(standard Helvetica font, no extra libraries) and is the same every time.
"""


def _escape(text):
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def numbered_pdf(pages=3, title="Chapify sample document", width=595, height=842):
    """Bytes of an A4 PDF whose pages show ``title`` and "Page n of N"."""
    if pages < 1:
        raise ValueError("A PDF needs at least one page.")

    objects = []  # object bodies; object number = index + 1

    def add(body):
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_obj = add(b"")  # filled in below, once the page objects exist
    page_numbers = []

    for number in range(1, pages + 1):
        stream = (
            f"0.85 0.88 0.92 RG 2 w 40 40 {width - 80} {height - 80} re S\n"
            f"BT /F1 20 Tf 60 {height - 90} Td ({_escape(title)}) Tj ET\n"
            f"BT /F1 96 Tf {width / 2 - 70:.0f} {height / 2:.0f} Td ({number}) Tj ET\n"
            f"BT /F1 16 Tf {width / 2 - 45:.0f} {height / 2 - 40:.0f} Td (Page {number} of {pages}) Tj ET\n"
        ).encode("ascii", "replace")
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_numbers.append(
            add(
                (
                    f"<< /Type /Page /Parent {pages_obj} 0 R /MediaBox [0 0 {width} {height}] "
                    f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>"
                ).encode("ascii")
            )
        )

    kids = " ".join(f"{number} 0 R" for number in page_numbers)
    objects[pages_obj - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode("ascii")
    catalog = add(f"<< /Type /Catalog /Pages {pages_obj} 0 R >>".encode("ascii"))

    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output += b"%d 0 obj\n" % number + body + b"\nendobj\n"

    xref = len(output)
    output += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        output += b"%010d 00000 n \n" % offset
    output += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, xref)
    return bytes(output)
