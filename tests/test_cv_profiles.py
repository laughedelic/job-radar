"""CV format/security boundaries, private replacement, frozen AI inputs and profile tabs."""
import io
import asyncio
import json
import zipfile
import socket
import struct
import subprocess
import sys
import threading
from xml.sax.saxutils import escape

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.platform import account_deletion, cv, cv_extract, profile, search_suggestions
from job_radar.platform.cv_contract import CVError, ERRORS, MAX_UPLOAD
from job_radar.platform.evaluation import Evaluator, context, evaluation_key, screening_key
from job_radar.platform.models import Assessment, Settings
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import execute_run
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import empty_platform as platform, sign_in
from test_search_suggestions import enqueue, response, source_factory
from anthropic_fakes import client as fake_client

CV_TEXT = 'PRIVATE_CV_EXPERIENCE: Built distributed Python services and PostgreSQL platforms.'


def docx_bytes(text=CV_TEXT, *, extra=None, relationships='', document_xml=None):
    data=io.BytesIO()
    with zipfile.ZipFile(data,'w',zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        archive.writestr('_rels/.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        archive.writestr('word/document.xml', document_xml if document_xml is not None else '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'+escape(text)+'</w:t></w:r></w:p></w:body></w:document>')
        if relationships:archive.writestr('word/_rels/document.xml.rels',relationships)
        for key,value in (extra or {}).items():archive.writestr(key,value)
    return data.getvalue()


def odt_bytes(text=CV_TEXT, *, extra=None, body_xml=None, styles_xml=None, manifest_xml=None, mimetype='application/vnd.oasis.opendocument.text'):
    data=io.BytesIO()
    content=(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content'
        ' xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
        ' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
        ' xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
        ' xmlns:form="urn:oasis:names:tc:opendocument:xmlns:form:1.0"'
        ' xmlns:script="urn:oasis:names:tc:opendocument:xmlns:script:1.0"'
        ' xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<office:scripts/>'
        '<office:body><office:text>'
        '<office:forms form:automatic-focus="false" form:apply-design-mode="false"/>'
        +(body_xml if body_xml is not None else f'<text:p>{escape(text)}</text:p>')
        +'</office:text></office:body></office:document-content>'
    )
    manifest=manifest_xml or (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        '</manifest:manifest>'
    )
    with zipfile.ZipFile(data,'w',zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('mimetype',mimetype,compress_type=zipfile.ZIP_STORED)
        archive.writestr('META-INF/manifest.xml',manifest)
        archive.writestr('Configurations2/accelerator/current.xml',b'')
        archive.writestr('content.xml',content)
        if styles_xml is not None:archive.writestr('styles.xml',styles_xml)
        for key,value in (extra or {}).items():archive.writestr(key,value)
    return data.getvalue()


def pdf_bytes(text='Built Python services and PostgreSQL platforms.', *, active=False, encrypted=False, pages=1):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject, TextStringObject
    writer=PdfWriter()
    for _ in range(pages):
        page=writer.add_blank_page(width=595,height=842)
        font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),NameObject('/BaseFont'):NameObject('/Helvetica')})
        page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):font})})
        stream=DecodedStreamObject();stream.set_data(b'BT /F1 12 Tf 72 720 Td ('+text.encode('ascii')+b') Tj ET')
        page[NameObject('/Contents')]=writer._add_object(stream)
    if active:writer._root_object[NameObject('/OpenAction')]=DictionaryObject({NameObject('/S'):NameObject('/JavaScript'),NameObject('/JS'):TextStringObject('app.alert("blocked");')})
    if encrypted:writer.encrypt('synthetic-password')
    output=io.BytesIO();writer.write(output);return output.getvalue()


@pytest.fixture
def parser(monkeypatch):
    calls=[]
    def extract(kind,data):
        calls.append(kind)
        try:return cv_extract.extract(kind,data)
        except CVError as exc:raise CVError(ERRORS.get(str(exc),ERRORS['format'])) from None
    monkeypatch.setattr(cv,'parse',extract)
    return calls


def upload(client,csrf,data=None,*,revision='none',name='resume.docx',**fields):
    return client.post('/preferences/cv/upload',data={'csrf':csrf,'revision':revision,**fields},
        files={'cv_file':(name,docx_bytes() if data is None else data,'application/octet-stream')})


def test_pdf_docx_text_tables_headers_and_unicode_are_bounded():
    assert 'Python services' in cv_extract.extract('pdf',pdf_bytes())
    xml='<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>Distributed systems</w:t></w:r></w:p></w:hdr>'
    assert cv_extract.extract('docx',docx_bytes('Python and PostgreSQL; ﬁeld work',extra={'word/header1.xml':xml}))=='Python and PostgreSQL; field work\nDistributed systems'
    odt_body=(
        '<text:h>Jane Doe</text:h>'
        '<text:p>Python<text:s text:c="2"/>and<text:tab/>PostgreSQL; ﬁeld<text:line-break/>work '
        '<text:a xlink:href="https://github.com/example">GitHub</text:a>'
        '<office:annotation><text:p>Hidden comment</text:p></office:annotation>'
        '<draw:frame><draw:image xlink:href="Pictures/avatar.png"/></draw:frame></text:p>'
    )
    odt_styles=(
        '<office:document-styles xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
        ' xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"'
        ' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        '<office:master-styles><style:master-page>'
        '<style:header><text:p>Senior Engineer</text:p></style:header>'
        '</style:master-page></office:master-styles></office:document-styles>'
    )
    extracted_odt=cv_extract.extract('odt',odt_bytes(body_xml=odt_body,styles_xml=odt_styles,extra={'Pictures/avatar.png':b'png'}))
    assert extracted_odt=='Jane Doe\nPython and PostgreSQL; field\nwork GitHub\nSenior Engineer'
    assert 'Hidden comment' not in extracted_odt
    assert cv_extract.extract('txt',b'\xef\xbb\xbfBuilt Python services\r\nwith PostgreSQL.')=='Built Python services\nwith PostgreSQL.'
    assert cv_extract.extract('md','# Engineer\n\n- Built **Python** services\n- [GitHub](https://github.com/example)'.encode())=='# Engineer\n\n- Built **Python** services\n- [GitHub](https://github.com/example)'


@pytest.mark.parametrize('kind,data,reason',[
    ('pdf',b'%PDF-not-a-real-document','format'),
    ('pdf',pdf_bytes(active=True),'unsafe'),
    ('pdf',pdf_bytes(encrypted=True),'encrypted'),
    ('pdf',pdf_bytes(pages=21),'limits'),
    ('pdf',pdf_bytes(text=''),'empty'),
    ('docx',b'not-a-zip','format'),
    ('docx',docx_bytes(extra={'../evil.xml':'<x/>'}),'unsafe'),
    ('docx',docx_bytes(extra={'word/vbaProject.bin':b'macro'}),'unsafe'),
    ('docx',docx_bytes(extra={'word/embeddings/object.bin':b'embedded'}),'unsafe'),
    ('docx',docx_bytes(extra={'word/external.xml':'<!DOCTYPE foo [<!ENTITY x SYSTEM "file:///etc/passwd">]><foo>&x;</foo>'}),'format'),
    ('docx',docx_bytes('x'*40000),'limits'),
    ('docx',docx_bytes(relationships='<Relationships><Relationship Type="x/attachedTemplate" TargetMode="External" Target="https://example.test/malware"/></Relationships>'),'unsafe'),
    ('odt',b'not-a-zip','format'),
    ('odt',odt_bytes(mimetype='application/vnd.oasis.opendocument.spreadsheet'),'format'),
    ('odt',odt_bytes(manifest_xml='<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"><manifest:file-entry manifest:full-path="content.xml"><manifest:encryption-data/></manifest:file-entry></manifest:manifest>'),'encrypted'),
    ('odt',odt_bytes(extra={'../evil.xml':'<x/>'}),'unsafe'),
    ('odt',odt_bytes(extra={'Basic/Standard/Module1.xml':'<x/>'}),'unsafe'),
    ('odt',odt_bytes(extra={'ObjectReplacements/Object 1':b'ole'}),'unsafe'),
    ('odt',odt_bytes(body_xml='<text:p>Engineer CV</text:p><draw:object-ole/>'),'unsafe'),
    ('odt',odt_bytes(body_xml='<text:p>Engineer CV</text:p><form:form/>'),'unsafe'),
    ('odt',odt_bytes(body_xml='<text:p>Engineer CV <script:event-listener/></text:p>'),'unsafe'),
    ('odt',odt_bytes(body_xml='<text:p>Engineer CV <text:a xlink:href="javascript:alert(1)">click</text:a></text:p>'),'unsafe'),
    ('odt',odt_bytes(body_xml='<text:p>Engineer CV <text:a xlink:href="vnd.sun.star.script:Standard.Main">run</text:a></text:p>'),'unsafe'),
    ('odt',odt_bytes(body_xml='<text:p>Engineer CV <draw:image xlink:href="https://example.test/track.png"/></text:p>'),'unsafe'),
    ('odt',odt_bytes(extra={'meta.xml':'<!DOCTYPE foo [<!ENTITY x SYSTEM "file:///etc/passwd">]><foo>&x;</foo>'}),'format'),
    ('odt',odt_bytes('x'*40000),'limits'),
    ('txt',b'binary\x00content with text','format'),
    ('txt',b'\x80\x81invalid utf8 bytes','format'),
    ('txt','Engineer CV\x00hidden'.encode('utf-16'),'format'),
    ('txt','Engineer CV\x1b[31m'.encode('utf-16'),'format'),
    ('txt',b'Engineer CV with \x1b[31mANSI\x1b[0m escape','format'),
    ('txt',b'   \n\n  ','empty'),
    ('txt',b'a'*40000,'limits'),
    ('md',b'a'*(600*1024),'limits'),
    ('md',b'\xff'*(600*1024),'format'),
    ('docx',docx_bytes(relationships='<Relationships><Relationship Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target="javascript:alert(1)"/></Relationships>'),'unsafe'),
    ('docx',docx_bytes(relationships='<Relationships><Relationship Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target="file:///etc/passwd"/></Relationships>'),'unsafe'),
])
def test_dangerous_invalid_encrypted_and_excessive_documents_are_rejected(kind,data,reason):
    with pytest.raises(CVError,match=reason):cv_extract.extract(kind,data)


def test_normal_pdf_viewer_hints_links_and_empty_acroform_are_tolerated():
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject

    def build(mutate):
        writer = PdfWriter()
        page = writer.add_blank_page(width=595, height=842)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 72 720 Td (Built Python services and PostgreSQL platforms.) Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        mutate(writer, page)
        output = io.BytesIO()
        writer.write(output)
        return output.getvalue()

    # Harmless /OpenAction array destination, /GoTo dict, schemeless /URI, and empty /AcroForm are tolerated.
    for mutate in [
        lambda w, p: w._root_object.__setitem__(NameObject('/OpenAction'), ArrayObject([p.indirect_reference, NameObject('/Fit')])),
        lambda w, p: w._root_object.__setitem__(NameObject('/OpenAction'), DictionaryObject({NameObject('/S'): NameObject('/GoTo'), NameObject('/D'): ArrayObject([p.indirect_reference, NameObject('/Fit')])})),
        lambda w, p: p.__setitem__(NameObject('/Annots'), ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Link'),
            NameObject('/Rect'): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject('/A'): DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject('linkedin.com/in/candidate')}),
        })])),
        lambda w, p: w._root_object.__setitem__(NameObject('/AcroForm'), DictionaryObject({NameObject('/Fields'): ArrayObject([])})),
        lambda w, p: w._root_object.__setitem__(NameObject('/URI'), DictionaryObject({NameObject('/Base'): TextStringObject('https://example.test/')})),
        lambda w, p: p.__setitem__(NameObject('/Annots'), ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Link'),
            NameObject('/Rect'): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject('/A'): DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): w._add_object(TextStringObject('https://example.test/cv'))}),
        })])),
    ]:
        assert 'Python services' in cv_extract.extract('pdf', build(mutate))

    # Dangerous URI schemes, non-GoTo OpenAction, and non-empty AcroForm remain rejected.
    for mutate in [
        lambda w, p: p.__setitem__(NameObject('/Annots'), ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Link'),
            NameObject('/Rect'): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject('/A'): DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject('javascript:alert(1)')}),
        })])),
        lambda w, p: p.__setitem__(NameObject('/Annots'), ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Link'),
            NameObject('/Rect'): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject('/A'): DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): w._add_object(TextStringObject('javascript:alert(1)'))}),
        })])),
        lambda w, p: w._root_object.__setitem__(NameObject('/URI'), DictionaryObject({NameObject('/Base'): TextStringObject('javascript:alert(1)')})),
        lambda w, p: p.__setitem__(NameObject('/Annots'), ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Link'),
            NameObject('/Rect'): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject('/PA'): DictionaryObject({NameObject('/S'): NameObject('/SubmitForm')}),
        })])),
        lambda w, p: w._root_object.__setitem__(NameObject('/OpenAction'), DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject('https://example.test')})),
        lambda w, p: w._root_object.__setitem__(NameObject('/OpenAction'), DictionaryObject({
            NameObject('/S'): NameObject('/GoTo'), NameObject('/D'): ArrayObject([p.indirect_reference, NameObject('/Fit')]),
            NameObject('/Next'): DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject('https://example.test')}),
        })),
        lambda w, p: w._root_object.__setitem__(NameObject('/AcroForm'), DictionaryObject({NameObject('/Fields'): ArrayObject([DictionaryObject({NameObject('/T'): TextStringObject('field')})])})),
    ]:
        with pytest.raises(CVError, match='unsafe'):
            cv_extract.extract('pdf', build(mutate))


def test_pdf_outlines_and_tagged_struct_trees_are_tolerated_without_weakening_action_checks():
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject

    def build(mutate):
        writer = PdfWriter()
        page = writer.add_blank_page(width=595, height=842)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 72 720 Td (Built Python services and PostgreSQL platforms.) Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        mutate(writer, page)
        output = io.BytesIO()
        writer.write(output)
        return output.getvalue()

    def add_long_outlines(writer, page, count=30, item_action=None):
        outlines = DictionaryObject({NameObject('/Type'): NameObject('/Outlines'), NameObject('/Count'): NumberObject(count)})
        outlines_ref = writer._add_object(outlines)
        refs = []
        for idx in range(count):
            item = DictionaryObject({
                NameObject('/Title'): TextStringObject(f'Heading {idx}'),
                NameObject('/Parent'): outlines_ref,
            })
            if idx == count - 1 and item_action is not None:
                item[NameObject('/A')] = item_action
            else:
                item[NameObject('/Dest')] = ArrayObject([page.indirect_reference, NameObject('/Fit')])
            refs.append(writer._add_object(item))
        for idx, ref in enumerate(refs):
            obj = ref.get_object()
            if idx > 0:
                obj[NameObject('/Prev')] = refs[idx - 1]
            if idx + 1 < count:
                obj[NameObject('/Next')] = refs[idx + 1]
        outlines[NameObject('/First')] = refs[0]
        outlines[NameObject('/Last')] = refs[-1]
        writer._root_object[NameObject('/Outlines')] = outlines_ref

    def add_tagged_struct_tree(writer, page, depth=25, attr=None, omit_type=False):
        root = DictionaryObject({NameObject('/Type'): NameObject('/StructTreeRoot')})
        root_ref = writer._add_object(root)
        parent_ref = root_ref
        for idx in range(depth):
            elem = DictionaryObject({
                NameObject('/S'): NameObject('/P' if idx else '/Document'),
                NameObject('/P'): parent_ref,
                NameObject('/Pg'): page.indirect_reference,
            })
            if not omit_type:
                elem[NameObject('/Type')] = NameObject('/StructElem')
            if idx == depth - 1:
                elem[NameObject('/A')] = attr if attr is not None else DictionaryObject({
                    NameObject('/O'): NameObject('/Layout'),
                    NameObject('/Placement'): NameObject('/Block'),
                    NameObject('/TextAlign'): NameObject('/Center'),
                })
            elif idx == 1:
                elem[NameObject('/A')] = ArrayObject([
                    DictionaryObject({NameObject('/O'): NameObject('/List'), NameObject('/ListNumbering'): NameObject('/Disc')}),
                    NumberObject(0),
                ])
            elem_ref = writer._add_object(elem)
            parent_ref.get_object()[NameObject('/K')] = ArrayObject([elem_ref])
            parent_ref = elem_ref
        writer._root_object[NameObject('/StructTreeRoot')] = root_ref

    # Safe LibreOffice/Ghostscript-style outlines (30 bookmarks) and deep tagged structure trees pass.
    for mutate in [
        lambda w, p: add_long_outlines(w, p, count=30),
        lambda w, p: add_long_outlines(w, p, count=5, item_action=DictionaryObject({NameObject('/S'): NameObject('/GoTo'), NameObject('/D'): ArrayObject([p.indirect_reference, NameObject('/Fit')])})),
        lambda w, p: add_tagged_struct_tree(w, p, depth=25),
        lambda w, p: add_tagged_struct_tree(w, p, depth=10, omit_type=True),
    ]:
        assert 'Python services' in cv_extract.extract('pdf', build(mutate))

    # Malicious actions in outlines, chained /Next action arrays, spoofed annotations, or struct attributes remain rejected.
    for mutate in [
        lambda w, p: add_long_outlines(w, p, count=4, item_action=DictionaryObject({NameObject('/S'): NameObject('/SubmitForm')})),
        lambda w, p: p.__setitem__(NameObject('/Annots'), ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Link'),
            NameObject('/Rect'): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject('/A'): DictionaryObject({
                NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject('https://example.test'),
                NameObject('/Next'): ArrayObject([DictionaryObject({NameObject('/S'): NameObject('/SubmitForm')})]),
            }),
        })])),
        lambda w, p: p.__setitem__(NameObject('/Annots'), ArrayObject([DictionaryObject({
            NameObject('/Type'): NameObject('/StructElem'), NameObject('/S'): NameObject('/Link'),
            NameObject('/Rect'): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)]),
            NameObject('/A'): DictionaryObject({NameObject('/O'): NameObject('/Layout'), NameObject('/S'): NameObject('/Named'), NameObject('/N'): NameObject('/Print')}),
        })])),
        lambda w, p: add_tagged_struct_tree(w, p, depth=3, attr=DictionaryObject({NameObject('/O'): NameObject('/Layout'), NameObject('/S'): NameObject('/Named')})),
        lambda w, p: add_tagged_struct_tree(w, p, depth=3, attr=DictionaryObject({NameObject('/Type'): NameObject('/Action'), NameObject('/O'): NameObject('/Layout')})),
    ]:
        with pytest.raises(CVError, match='unsafe'):
            cv_extract.extract('pdf', build(mutate))

    # Pathological inline container nesting still hits the depth limit.
    def add_deep_inline_arrays(writer, _page):
        nested = ArrayObject([NumberObject(1)])
        for _ in range(45):
            nested = ArrayObject([nested])
        writer._root_object[NameObject('/CustomNested')] = nested

    with pytest.raises(CVError, match='limits'):
        cv_extract.extract('pdf', build(add_deep_inline_arrays))


def test_real_world_pdf_docx_and_utf16_edge_cases():
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, IndirectObject, NameObject, TextStringObject

    def build_pdf(text='Built Python services and PostgreSQL platforms.', *, owner_only=False, user_pwd=None, mutate=None):
        writer = PdfWriter()
        page = writer.add_blank_page(width=595, height=842)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 72 720 Td (' + text.encode('ascii') + b') Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        if mutate:
            mutate(writer, page)
        if owner_only:
            writer.encrypt(user_password='', owner_password='owner-only-secret')
        elif user_pwd:
            writer.encrypt(user_password=user_pwd, owner_password='owner-secret')
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    # Owner-password-only (permissions-locked, readable without password) PDFs pass; user-password PDFs fail.
    assert 'Python services' in cv_extract.extract('pdf', build_pdf(owner_only=True))
    with pytest.raises(CVError, match='encrypted'):
        cv_extract.extract('pdf', build_pdf(user_pwd='secret-open-pwd'))

    # Trailing space after %PDF-1.x header passes.
    raw = build_pdf()
    spaced_header = raw.replace(b'%PDF-1.3\n', b'%PDF-1.3 \n', 1) if b'%PDF-1.3\n' in raw else raw.replace(b'\n', b' \n', 1)
    assert 'Python services' in cv_extract.extract('pdf', spaced_header)

    # Non-strict PDF with a dangling indirect reference falls back to strict=False and passes,
    # while a non-strict PDF carrying forbidden /JavaScript is still rejected as unsafe.
    dangling = build_pdf(mutate=lambda w, _p: w._root_object.__setitem__(NameObject('/DanglingNote'), IndirectObject(9999, 0, w)))
    assert 'Python services' in cv_extract.extract('pdf', dangling)
    dangling_evil = build_pdf(mutate=lambda w, _p: (
        w._root_object.__setitem__(NameObject('/DanglingNote'), IndirectObject(9999, 0, w)),
        w._root_object.__setitem__(NameObject('/JavaScript'), TextStringObject('app.alert(1)')),
    ))
    with pytest.raises(CVError, match='unsafe'):
        cv_extract.extract('pdf', dangling_evil)

    # Duplicate dictionary key falls back to strict=False and still extracts text.
    dup_key = build_pdf().replace(b'/Type /Catalog', b'/Type /Catalog /Lang (en) /Lang (en)', 1)
    assert 'Python services' in cv_extract.extract('pdf', dup_key)

    # Whitespace-padded PDF (>30,000 raw chars, <30,000 cleaned chars) passes.
    padded = build_pdf('Python ' + (' ' * 35000) + 'PostgreSQL services')
    assert cv_extract.extract('pdf', padded) == 'Python PostgreSQL services'

    # DOCX schemeless and whitespace-padded hyperlinks pass.
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target="www.linkedin.com/in/candidate"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target=" https://github.com/candidate "/>'
        '</Relationships>'
    )
    assert 'Built distributed Python' in cv_extract.extract('docx', docx_bytes(relationships=rels))

    # Strict Open XML DOCX namespace plus <w:tab/> and <w:br/> extract cleanly without gluing words.
    strict_doc = (
        '<w:document xmlns:w="http://purl.oclc.org/ooxml/wordprocessingml/main">'
        '<w:body><w:p><w:r><w:t>Python</w:t><w:tab/><w:t>Java</w:t><w:br/><w:t>PostgreSQL</w:t></w:r></w:p></w:body>'
        '</w:document>'
    )
    assert cv_extract.extract('docx', docx_bytes(document_xml=strict_doc)) == 'Python Java\nPostgreSQL'

    # High-compression repetitive DOCX XML (~150:1, well under 2 MiB actual size) passes.
    repetitive_styles = '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">' + ('<!-- ' + 'a' * 200 + ' -->') * 400 + '</w:styles>'
    assert 'Built distributed Python' in cv_extract.extract('docx', docx_bytes(extra={'word/styles.xml': repetitive_styles}))

    # UTF-16 LE and BE with BOM pass for TXT/MD.
    sample = 'Senior QA Engineer — Kubernetes & Linux'
    assert cv_extract.extract('txt', b'\xff\xfe' + sample.encode('utf-16-le')) == sample
    assert cv_extract.extract('md', b'\xfe\xff' + sample.encode('utf-16-be')) == sample


def test_odt_txt_and_md_uploads_extract_and_escape_safely(platform, parser):
    db, key, alice, _ = platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        assert upload(client, csrf, odt_bytes('ODT_CV: Kubernetes QA Engineer'), name='resume.odt').status_code == 200
        page = client.get('/preferences/cv')
        assert 'resume.odt' in page.text and 'ODT_CV: Kubernetes QA Engineer' in page.text
        with Store(db) as store:
            rev = cv.metadata(store, alice)['revision']
        assert upload(client, csrf, b'TXT_CV: Linux reliability engineer', revision=rev, name='resume.txt').status_code == 200
        with Store(db) as store:
            rev = cv.metadata(store, alice)['revision']
        md_payload = b'# Engineer\n\n- Built <script>alert(1)</script> tooling in Python'
        assert upload(client, csrf, md_payload, revision=rev, name='resume.md').status_code == 200
        page = client.get('/preferences/cv')
        assert 'resume.md' in page.text
        assert '&lt;script&gt;alert(1)&lt;/script&gt;' in page.text
        assert '<script>alert(1)</script>' not in page.text
        assert parser == ['odt', 'txt', 'md']


def test_private_upload_replace_validation_and_removal_are_atomic(platform,parser):
    db,key,alice,bob=platform
    with Store(db) as store:
        store.save_settings(alice,Settings(target_roles='Backend ownership',filtering_notes='Only job review.',search_notes='Only search generation.'))
        other=store.settings(bob).model_dump_json()
    with TestClient(create_app(db,key)) as client:
        assert client.get('/preferences/cv',follow_redirects=False).status_code==303
        csrf=sign_in(client)
        assert upload(client,'wrong').status_code==403 and not parser
        denied=client.post('/preferences/cv/upload',data={'csrf':csrf,'revision':'none'},files={'cv_file':('resume.docx',docx_bytes())},headers={'Origin':'https://other.test'})
        assert denied.status_code==403 and not parser
        original_file=docx_bytes()
        assert upload(client,csrf,original_file,user_id=bob).status_code==200
        page=client.get('/preferences/cv');assert CV_TEXT in page.text and 'Text used by AI' in page.text
        with Store(db) as store:
            settings=store.settings(alice);original=cv.metadata(store,alice)
            assert profile.ready(settings)
            assert store.db.execute('SELECT count(*) FROM user_cvs').fetchone()[0]==1
            assert CV_TEXT not in store.db.execute('SELECT settings_json FROM user_settings WHERE user_id=?',(alice,)).fetchone()[0]
            raw=store.db.execute('SELECT file_ciphertext FROM user_cvs WHERE user_id=?',(alice,)).fetchone()[0]
            assert cv.unseal(Vault(key),alice,'file',raw)==original_file
            assert cv.text(settings,Vault(key),alice)==CV_TEXT
            with pytest.raises(CVError):cv.text(settings,Vault(key),bob)
            with pytest.raises(CVError):cv.unseal(Vault(key),alice,'text',raw)
        assert upload(client,csrf,b'invalid',revision=original['revision'],name='malicious.pdf').status_code==400
        assert upload(client,csrf,revision='stale').status_code==409
        with Store(db) as store:assert cv.metadata(store,alice)==original
        assert upload(client,csrf,pdf_bytes(),revision=original['revision'],name='updated.pdf').status_code==200
        with Store(db) as store:
            current=cv.metadata(store,alice)
            assert current['filename']=='updated.pdf' and current['revision']!=original['revision']
            assert store.settings(bob).model_dump_json()==other
            assert not cv.metadata(store,bob)
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert client.post('/preferences/cv/remove',data={'csrf':csrf,'revision':original['revision']}).status_code==409
        assert client.post('/preferences/cv/remove',data={'csrf':csrf,'revision':current['revision']}).status_code==200
        with Store(db) as store:
            assert not cv.metadata(store,alice) and store.settings(alice).cv_context is None
            assert store.db.execute('SELECT setup_complete FROM workspace_state WHERE user_id=?',(alice,)).fetchone()[0]==0
            with pytest.raises(ValueError,match='Upload a CV'):store.enqueue(alice,'pipeline')
            assert not store.db.execute('PRAGMA foreign_key_check').fetchone()
        sign_in(client,'bob@example.test')
        assert CV_TEXT not in client.get('/preferences/cv').text


def test_streamed_size_filename_rate_and_parser_failures_preserve_current_cv(platform,parser,monkeypatch):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client);assert upload(client,csrf).status_code==200
        with Store(db) as store:before=cv.metadata(store,alice);frozen=store.settings(alice).model_dump_json()
        for name in ['resume.exe','../resume.pdf','C:resume.pdf','bad\x00.pdf']:
            assert upload(client,csrf,revision=before['revision'],name=name).status_code==400
        assert upload(client,csrf,b'x'*(MAX_UPLOAD+1),revision=before['revision']).status_code==413
        assert client.post('/preferences/cv/upload',content=iter([b'x'*1024*1024]*6)).status_code==413
        monkeypatch.setattr(cv,'parse',lambda *_:(_ for _ in ()).throw(CVError(ERRORS['unavailable'])))
        assert 'previous CV is unchanged' in upload(client,csrf,revision=before['revision']).text
        with Store(db) as store:
            assert cv.metadata(store,alice)==before and store.settings(alice).model_dump_json()==frozen
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        for _ in range(10):upload(client,csrf,revision=before['revision'])
        assert 'upload limit reached' in upload(client,csrf,revision=before['revision']).text


def test_cv_snapshots_hash_content_keep_old_runs_and_reach_both_evaluators(platform,parser,row,monkeypatch):
    db,key,alice,_=platform
    with Store(db) as store:
        store.save_settings(alice,Settings(background='Unlisted distributed systems ownership.',additional_skills='Rust and Kubernetes',education='Additional systems training.',target_roles='Platform ownership',screening='jev',summaries=True,max_jobs=1))
        cv.replace(store,Vault(key),alice,'none','cv.docx',docx_bytes(),CV_TEXT)
        settings=store.settings(alice);run=store.enqueue(alice,'evaluate')
        frozen=store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(run,)).fetchone()[0]
        before_key=evaluation_key(row,settings);before_screen=screening_key(row,settings)
        revision=cv.metadata(store,alice)['revision']
        cv.replace(store,Vault(key),alice,revision,'renamed.docx',docx_bytes(),CV_TEXT)
        assert evaluation_key(row,store.settings(alice))==before_key
        assert screening_key(row,store.settings(alice))==before_screen
        cv.replace(store,Vault(key),alice,cv.metadata(store,alice)['revision'],'new.docx',docx_bytes('New CV experience in Go and storage.'),'New CV experience in Go and storage.')
        assert evaluation_key(row,store.settings(alice))!=before_key
        assert store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(run,)).fetchone()[0]==frozen
        assert cv.text(Settings.model_validate_json(frozen),Vault(key),alice)==CV_TEXT
        captured={}
        def stage(name):
            def run_stage(self,state,*args):captured[name]=state;return Assessment(summary='Advertised backend role.')
            return run_stage
        monkeypatch.setattr(Evaluator,'jev',stage('jev'));monkeypatch.setattr(Evaluator,'text',stage('text'))
        execute_run(store,Vault(key),store.claim())
        for state in captured.values():
            assert state['candidate']['cv_experience']==CV_TEXT
            assert state['candidate']['additional_skills']=='Rust and Kubernetes'
            assert state['candidate']['background']=='Unlisted distributed systems ownership.'
            assert state['candidate']['education']=='Additional systems training.'
            assert 'current_title' not in state['candidate']
            assert 'text_ciphertext' not in json.dumps(state)
        assert set(captured)=={'jev','text'}
        assert CV_TEXT not in store.db.execute('SELECT config_json FROM evaluations LIMIT 1').fetchone()[0]


def test_generator_uses_cv_and_enrichment_but_not_filtering_notes(platform,parser,payload):
    db,key,alice,_=platform
    captured=[]
    def ai(request):captured.append(json.loads(request.content));return response()
    with Store(db) as store:
        store.save_settings(alice,Settings(background='Experience beyond the CV.',additional_skills='Extra Rust skills.',education='Additional systems training.',target_roles='Backend ownership',filtering_notes='DO_NOT_SEND_FILTER',search_notes='Useful infrastructure title variants.'))
        store.save_secret(alice,'anthropic','synthetic-development-only',Vault(key))
        cv.replace(store,Vault(key),alice,'none','cv.docx',docx_bytes(),CV_TEXT)
        settings=store.settings(alice);ident=enqueue(store,alice)
        with fake_client(ai) as client:
            assert search_suggestions.execute(store,Vault(key),store.claim(),client=client,source_factory=source_factory(payload,[]))=='complete'
        sent=json.dumps(captured)
        assert CV_TEXT in sent and 'Experience beyond the CV.' in sent and 'Extra Rust skills.' in sent
        assert 'DO_NOT_SEND_FILTER' not in sent and 'text_ciphertext' not in sent
        assert 'Additional systems training.' in sent
        changed=settings.model_copy(update={'additional_skills':'Other skills.'})
        assert search_suggestions.profile_hash(changed)!=search_suggestions.profile_hash(settings)
        assert search_suggestions.profile_hash(settings.model_copy(update={'education':'New training.'}))!=search_suggestions.profile_hash(settings)
        assert not store.db.execute('SELECT 1 FROM deliveries').fetchone()




def test_submenus_merge_only_owned_section_and_new_setup_requires_cv(platform,parser):
    db,key,alice,bob=platform
    with Store(db) as store:
        store.save_settings(alice,Settings(background='',target_roles=''))
        with store.db:store.db.execute('INSERT INTO workspace_state(user_id,setup_complete) VALUES (?,0)',(alice,))
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/setup',data={'csrf':csrf,'target_roles':'Backend ownership','profile_version':'3'}).status_code==405
        for route,field,value in [('experience','background','Projects absent from my CV.'),('skills','additional_skills','Rust, Kafka, NATS'),('target-role','target_roles','Backend ownership')]:
            page=client.post('/preferences/'+route,data={'csrf':csrf,'profile_version':'3',field:value,'user_id':bob,'run_budget':'99','cv_context':'injected'})
            assert page.status_code==200 and value in page.text
        with Store(db) as store:
            assert not profile.ready(store.settings(alice))
            assert not store.settings(bob).additional_skills
            assert store.settings(alice).run_budget==2
        assert upload(client,csrf).status_code==200
        with Store(db) as store:
            assert profile.ready(store.settings(alice))
            assert store.db.execute('SELECT setup_complete FROM workspace_state WHERE user_id=?',(alice,)).fetchone()[0]==1
        assert 'Experience &amp; skills' not in client.get('/preferences').text
        assert client.get('/preferences/experience').text.count('name="background"')==1
        assert 'name="target_roles"' not in client.get('/preferences/experience').text


def test_removed_cv_history_keeps_missing_key_guard_and_account_purge(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        store.save_settings(bob,Settings(target_roles='Backend ownership'))
        cv.replace(store,Vault(key),bob,'none','cv.docx',docx_bytes(),CV_TEXT)
        ident=store.enqueue(bob,'evaluate')
        with store.db:store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?",(ident,))
        cv.remove(store,bob,cv.metadata(store,bob)['revision'])
        assert cv.key_required(store)
        saved_key=key.read_bytes();key.unlink()
        with pytest.raises(ValueError,match='Master key is missing'):create_app(db,key)
        assert not key.exists()
        key.write_bytes(saved_key);key.chmod(0o600)
        cv.replace(store,Vault(key),alice,'none','other.docx',docx_bytes(),CV_TEXT)
        account_deletion.request(store,bob)
        assert account_deletion.purge_one(store)
        assert not store.db.execute('SELECT 1 FROM user_cvs WHERE user_id=?',(bob,)).fetchone()
        assert cv.text(store.settings(alice),Vault(key),alice)==CV_TEXT
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()


def test_child_seccomp_denies_new_connections_processes_parent_signals_and_file_writes(tmp_path):
    script='''import ctypes,errno,os,platform,socket,sys
from job_radar.platform.cv_sandbox import restrict
restrict()
for action in (lambda:socket.socket(),lambda:os.fork(),lambda:os.kill(os.getppid(),0),lambda:open(sys.argv[1],'w')):
    try:action()
    except PermissionError:pass
    else:raise AssertionError('Sandbox allowed a forbidden action')
libc=ctypes.CDLL(None,use_errno=True)
queued=(129,297) if platform.machine()=='x86_64' else (138,240)
for call in queued:
    # Signal zero and null siginfo cannot send a real signal if the filter
    # regresses. The filter must reject before the kernel validates arguments.
    ctypes.set_errno(0)
    assert libc.syscall(call,os.getppid(),0,0,0)==-1
    assert ctypes.get_errno()==errno.EPERM
print('sandbox restrictions passed')
'''
    result=subprocess.run([sys.executable,'-c',script,str(tmp_path/'forbidden')],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr
    assert result.stdout.strip()=='sandbox restrictions passed'


@pytest.mark.parametrize('reply',[{'text':'short'},{'error':'untrusted upstream diagnostic'},{'text':'x'*30001},{'text':'safe text\x00unsafe'},{'text':'safe CV experience','extra':'untrusted'}])
def test_parser_ipc_rejects_invalid_or_untrusted_responses(tmp_path,monkeypatch,reply):
    path=str(tmp_path/'parser.sock')
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path);listener.listen(1)
        def send():
            connection,_=listener.accept()
            with connection:
                header=connection.recv(5);size=struct.unpack('!cI',header)[1]
                remaining=size
                while remaining:remaining-=len(connection.recv(remaining))
                raw=json.dumps(reply).encode();connection.sendall(struct.pack('!I',len(raw))+raw)
        thread=threading.Thread(target=send);thread.start()
        monkeypatch.setenv('JOB_RADAR_CV_SOCKET',path)
        with pytest.raises(CVError,match='unavailable'):cv.parse('pdf',b'fake document')
        thread.join(timeout=5);assert not thread.is_alive()


def test_plain_text_preview_is_escaped_and_no_original_is_served(platform,parser):
    db,key,_,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        page=upload(client,csrf,docx_bytes('<script>private CV text</script>'),name='<script>.docx')
        assert page.status_code==200 and '&lt;script&gt;private CV text&lt;/script&gt;' in page.text
        assert '<script>private CV text</script>' not in page.text
        assert client.get('/preferences/cv/download').status_code==404


def test_compose_keeps_cv_parser_away_from_networks_data_and_credentials():
    from pathlib import Path
    import yaml
    services=yaml.safe_load(Path('compose.yaml').read_text())['services']
    isolated=services['cv-parser']
    assert isolated['network_mode']=='none' and isolated['read_only']
    assert isolated['cap_drop']==['ALL'] and 'no-new-privileges:true' in isolated['security_opt']
    assert isolated['volumes']==['cv_socket:/run/job-radar-cv']
    assert isolated['environment']=={'JOB_RADAR_CV_SANDBOX':'1'}
    assert 'cv_socket:/run/job-radar-cv' in services['web']['volumes']
    assert 'cv_socket:/run/job-radar-cv' not in services['worker']['volumes']




@pytest.mark.parametrize('mode',['evaluate','suggest_searches'])
def test_unreadable_cv_stops_before_provider_spending(platform,mode):
    db,key,alice,_=platform
    with Store(db) as store:
        store.save_settings(alice,Settings(background='',target_roles='Backend ownership',screening='llm'))
        cv.replace(store,Vault(key),alice,'none','cv.docx',docx_bytes(),CV_TEXT)
        settings=store.settings(alice);settings.cv_context.text_ciphertext='x'*100
        store.save_settings(alice,settings)
        store.save_secret(alice,'anthropic','synthetic-credential',Vault(key))
        ident=enqueue(store,alice) if mode=='suggest_searches' else store.enqueue(alice,'evaluate')
        def forbidden(_):raise AssertionError('A bad CV must not reach the provider')
        with fake_client(forbidden) as client:
            execute_run(store,Vault(key),store.claim(),client=client)
        error=store.db.execute('SELECT error FROM app_runs WHERE id=?',(ident,)).fetchone()[0]
        assert 'could not be unlocked' in error
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_one_owner_cannot_occupy_both_upload_slots(platform,parser):
    from job_radar.platform import sessions
    db,key,alice,_=platform
    with Store(db) as store:
        token=sessions.issue(store,alice)
        csrf=store.session(token)['csrf']
    app=create_app(db,key)
    request=httpx.Request('POST','http://testserver/preferences/cv/upload',data={'csrf':csrf,'revision':'none'},files={'cv_file':('cv.docx',docx_bytes())})
    body=request.read()
    async def check():
        started,release=asyncio.Event(),asyncio.Event()
        async def streamed():
            started.set();yield body[:20]
            await release.wait();yield body[20:]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver',cookies={'jr_session':token}) as client:
            first=asyncio.create_task(client.post('/preferences/cv/upload',content=streamed(),headers={'content-type':request.headers['content-type']}))
            await started.wait()
            second=await client.post('/preferences/cv/upload',data={'csrf':csrf,'revision':'none'},files={'cv_file':('cv.docx',docx_bytes())})
            assert second.status_code==429
            release.set();assert (await first).status_code==303
    asyncio.run(check())
