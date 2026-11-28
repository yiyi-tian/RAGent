"""生成小型PDF和确定性向量，不依赖网络、模型密钥或二进制测试附件。"""

from io import BytesIO
import math
import re

from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject
from pypdf.generic import DecodedStreamObject


def pdf_bytes(pages: list[str], encrypted=False) -> bytes:
    writer = PdfWriter()
    characters = sorted(set("".join(pages)))
    mappings = []
    for character in characters:
        encoded = character.encode("utf-16-be").hex()
        mappings.append(f"<{encoded}> <{encoded}>")
    cmap = DecodedStreamObject()
    cmap.set_data(
        (
            "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
            "/CMapName /TestUnicode def\n/CMapType 2 def\n"
            "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
            + str(len(mappings))
            + " beginbfchar\n"
            + "\n".join(mappings)
            + "\nendbfchar\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
        ).encode()
    )
    system = DictionaryObject(
        {
            NameObject("/Registry"): TextStringObject("Adobe"),
            NameObject("/Ordering"): TextStringObject("Identity"),
            NameObject("/Supplement"): NumberObject(0),
        }
    )
    descendant = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/CIDFontType0"),
            NameObject("/BaseFont"): NameObject("/STSong-Light"),
            NameObject("/CIDSystemInfo"): system,
        }
    )
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type0"),
            NameObject("/BaseFont"): NameObject("/STSong-Light"),
            NameObject("/Encoding"): NameObject("/Identity-H"),
            NameObject("/DescendantFonts"): ArrayObject([writer._add_object(descendant)]),
            NameObject("/ToUnicode"): writer._add_object(cmap),
        }
    )
    for text in pages:
        page = writer.add_blank_page(612, 792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        content = DecodedStreamObject()
        content.set_data(
            f"BT /F1 12 Tf 30 750 Td <{text.encode('utf-16-be').hex()}> Tj ET".encode()
        )
        page[NameObject("/Contents")] = writer._add_object(content)
    if encrypted:
        writer.encrypt("test-password")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class FixtureEmbedding:
    base_url = "http://localhost/fixture-embedding"
    model = "document-test"
    dimension = 31

    def __init__(self):
        self.calls = []
        self.fail = False

    def embed(self, texts):
        if self.fail:
            raise ValueError("模拟Embedding故障")
        self.calls.append(list(texts))
        vectors = []
        for text in texts:
            vector = [0.0] * self.dimension
            for kind, number in re.findall(r"(pdf|md|man)key(\d{2})", text):
                offset = {"pdf": 0, "md": 10, "man": 20}[kind]
                vector[offset + int(number)] = 1.0
            vector[-1] = 0.01
            length = math.sqrt(sum(value * value for value in vector))
            vectors.append([value / length for value in vector])
        return vectors
