from io import BytesIO
import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config import get_settings
from controllers import artifact_controller
from core.foundation import SecurityMiddleware, get_download_service
from services.download_service import DownloadService
from services.document_extract_service import DocumentExtractService
from services.search_service import SearchService
from services.youtube_transcript_service import (
    YoutubeTranscriptService, TranscriptDocument, TranscriptSegment,
)


def test_dedup_preserves_path_query_and_credentials_case():
    urls = ['HTTPS://EXAMPLE.COM/Path?q=A', 'https://example.com/Path?q=A',
            'https://example.com/path?q=A', 'https://example.com/Path?q=a',
            'https://User@EXAMPLE.COM/A', 'https://user@example.com/A']
    assert [r['url'] for r in SearchService._dedup([{'url': u} for u in urls])] == [urls[0], *urls[2:]]


@pytest.mark.asyncio
async def test_headed_failure_preserves_headless_and_other_retry():
    service = SearchService()
    urls = ['https://example.com/a', 'https://example.com/b']
    async def headed(url, *_args):
        if url == urls[0]:
            raise RuntimeError('failed')
        return {'success': True, 'content': 'headed'}
    with patch.object(service, '_extract_batch_headless', AsyncMock(return_value=[
        {'success': False, 'error': 'prior'}, {'success': False, 'error': 'prior'}
    ])), patch.object(service, '_extract_single_headed', side_effect=headed), patch(
        'services.search_service.ChallengeResolver.should_headed_retry', return_value=True
    ):
        result = await service.deep_extract(urls)
    assert result['results'][0]['error'] == 'prior'
    assert result['results'][1]['content'] == 'headed'


@pytest.mark.asyncio
async def test_transcript_artifact_readable_by_web(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), 'downloads_dir', str(tmp_path / 'downloads'))
    monkeypatch.setattr(get_settings(), 'keyless_web_enabled', True)
    downloads = DownloadService()
    service = YoutubeTranscriptService(None, downloads, None)
    document = TranscriptDocument({}, {'language_code': 'en'},
                                  (TranscriptSegment(0, 1000, 'Transcript body'),), 'today')
    monkeypatch.setattr(service, '_get_cached', AsyncMock(return_value=document))
    result = await service.get_transcript(url='https://youtu.be/YE7VzlLtp-4')
    artifact = result['artifact']
    assert artifact['content_url'].startswith('/artifacts/art_')
    app = FastAPI()
    app.add_middleware(SecurityMiddleware)
    app.include_router(artifact_controller.router, prefix='/artifacts')
    app.dependency_overrides[get_download_service] = lambda: downloads
    with TestClient(app) as client:
        response = client.get(artifact['content_url'])
    assert response.status_code == 200
    assert 'Transcript body' in response.text


def test_sparse_xlsx_is_bounded():
    openpyxl = pytest.importorskip('openpyxl')
    wb = openpyxl.Workbook()
    wb.active.cell(1048576, 16384, 'far away')
    data = BytesIO()
    wb.save(data)
    start = time.monotonic()
    result = DocumentExtractService(max_text_length=80)._extract_xlsx(data.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    assert result.success
    assert result.truncated
    assert len(result.content) <= 80
    assert time.monotonic() - start < 3
