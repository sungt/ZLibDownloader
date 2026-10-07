"""有效的测试 EPUB；不使用真实书籍或账户。"""
import io
import zipfile
from html import escape


def epub_bytes(title="测试书", body="用于受控下载测试的内容。"):
    files = {
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles><rootfile full-path="EPUB/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        "EPUB/content.opf": '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">test-fixture</dc:identifier><dc:title>' + escape(title) + '</dc:title><dc:language>zh</dc:language><meta property="dcterms:modified">2026-10-07T00:00:00Z</meta></metadata><manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/></manifest><spine><itemref idref="chapter"/></spine></package>',
        "EPUB/chapter.xhtml": '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>' + escape(title) + '</title></head><body><p>' + escape(body) + '</p></body></html>',
        "EPUB/nav.xhtml": '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>目录</title></head><body><nav epub:type="toc"><ol><li><a href="chapter.xhtml">正文</a></li></ol></nav></body></html>',
    }
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for path, text in files.items():
            info = zipfile.ZipInfo(path, date_time=(2026, 10, 7, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED if path == "mimetype" else zipfile.ZIP_DEFLATED
            archive.writestr(info, text.encode("utf-8"))
    return data.getvalue()


EPUB_BYTES = epub_bytes()
