"""One bounded, restartable Mistral job for retained evidence assets."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

from booksys_core.files import atomic_write
from library.file_evidence import CHAT_ENDPOINT, api_request, call_usage, json_object, normalize_reply
from library.locking import effect_guard

MAX_ASSETS = 64
MAX_INPUT_BYTES = 48 * 1024**2
FILL_SECONDS = 30 * 60  # Serial page reads can take a minute per asset.
POLL_SECONDS = 60
RETRY_SECONDS = 300
JOB_SECONDS = 25 * 3600  # Provider timeout is 24 hours. Allow one hour for readback.
JOBS = '/v1/batch/jobs'
FILES = '/v1/files'


def provider_id(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) else ''


class Batch:
    """Save requests until submission and results until the catalogue acknowledges them."""

    def __init__(self, path: Path, model: str, key: str, now: float):
        self.path, self.model, self.key, self.now = path, model, key, now
        try:
            self.state: dict[str, Any] = json.loads(path.read_text())
        except FileNotFoundError:
            self.state = {}
        if self.state.get('phase') == 'collecting' and self.state.get('model') != model:
            self.state = {}

    def member(self, asset: str) -> dict[str, Any] | None:
        members: dict[str, dict[str, Any]] = self.state.get('members', {})
        return members.get(asset)

    @property
    def finished(self) -> bool:
        return self.phase == 'finished'

    @property
    def phase(self) -> str:
        return str(self.state.get('phase', ''))

    @property
    def receipt(self) -> str:
        value: str = self.state['id']
        return value

    @property
    def can_add(self) -> bool:
        return self.state.get('phase', 'collecting') == 'collecting' and len(self.state.get('members', {})) < MAX_ASSETS

    @property
    def members(self) -> list[str]:
        return list(self.state.get('members', {}))

    @property
    def next_at(self) -> float:
        return float(self.state['next_at'])

    def save(self) -> None:
        atomic_write(self.path, json.dumps(self.state, separators=(',', ':')))

    @staticmethod
    def lines(asset: str, entry: dict[str, Any]) -> list[str]:
        return [json.dumps({'custom_id': f'{asset}:{page["page"]}', 'body': page['body']})
                for page in entry['pages']]

    def add(self, asset: str, entry: dict[str, Any]) -> bool:
        if not self.state:
            self.state = {'id': uuid4().hex, 'model': self.model, 'members': {},
                          'phase': 'collecting', 'next_at': self.now + FILL_SECONDS, 'input_bytes': 0}
        input_bytes = self.state.get('input_bytes')
        if input_bytes is None:
            input_bytes = sum(len(line) + 1 for key, value in self.state['members'].items()
                              for line in self.lines(key, value))
        size = sum(len(line) + 1 for line in self.lines(asset, entry))
        if self.members and input_bytes + size > MAX_INPUT_BYTES:
            self.state['next_at'] = self.now
            self.save()
            return False
        self.state['input_bytes'] = input_bytes + size
        self.state['members'][asset] = entry
        self.save()
        return True

    def acknowledge(self, assets: set[str]) -> None:
        if assets:
            for asset in assets:
                del self.state['members'][asset]
            if not self.members:
                self.state = {}
            self.save()

    def advance(self, needed: Callable[[str, dict[str, Any]], bool]) -> None:
        if not self.state:
            return
        phase = self.state['phase']
        if phase == 'finished':
            return
        if phase == 'collecting':
            if self.key and (not self.can_add or self.now >= self.next_at):
                self.acknowledge({asset for asset, entry in self.state['members'].items() if not needed(asset, entry)})
                if self.state:
                    self.submit()
            return
        expired = self.now >= self.state['expires_at']
        if self.key and (expired or self.now >= self.next_at):
            self.poll()
        if expired and self.phase == 'submitted':
            self.finish({})

    def submit(self) -> None:
        lines = [line for asset, entry in self.state['members'].items() for line in self.lines(asset, entry)]
        boundary = uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nbatch\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="evidence.jsonl"\r\n'
                'Content-Type: application/jsonl\r\n\r\n' + '\n'.join(lines) + '\n' +
                f'\r\n--{boundary}--\r\n').encode()
        guard = effect_guard.get()
        if guard is not None:
            guard()
        _, raw = api_request(FILES, self.key, data=body, content_type=f'multipart/form-data; boundary={boundary}')
        input_id = provider_id(json_object(raw).get('id'))
        if not input_id:
            self.finish({})
            return
        if guard is not None:
            guard()
        # Save the token before creating the job. A lost response is read back by token.
        self.state.update(phase='submitted', next_at=self.now + POLL_SECONDS, expires_at=self.now + JOB_SECONDS)
        self.state.pop('input_bytes', None)
        for entry in self.state['members'].values():
            for page in entry['pages']:
                del page['body']
        self.save()
        data = {'model': self.model, 'endpoint': CHAT_ENDPOINT, 'input_files': [input_id],
                'metadata': {'booksys_batch': self.state['id']}, 'timeout_hours': 24}
        status, raw = api_request(JOBS, self.key, data=json.dumps(data).encode())
        job_id = provider_id(json_object(raw).get('id'))
        if job_id:
            self.state['job_id'] = job_id
            self.save()
        elif 400 <= status < 500 and status != 408:
            self.finish({})

    def poll(self) -> None:
        self.state['next_at'] = self.now + POLL_SECONDS
        job_id = self.state.get('job_id')
        if not job_id:
            query = urlencode({'model': self.model, 'created_by_me': 'true', 'page_size': 100})
            _, raw = api_request(JOBS + '?' + query, self.key)
            jobs = json_object(raw).get('data')
            if isinstance(jobs, list):
                for job in jobs:
                    metadata = job.get('metadata') if isinstance(job, dict) else None
                    if isinstance(metadata, dict) and metadata.get('booksys_batch') == self.receipt:
                        if job_id := provider_id(job.get('id')):
                            self.state['job_id'] = job_id
                            break
            if not job_id:
                self.save()
                return
        status, raw = api_request(f'{JOBS}/{job_id}', self.key)
        job = json_object(raw)
        if status == 404:
            self.finish({})
        elif job.get('status') in ('SUCCESS', 'FAILED', 'TIMEOUT_EXCEEDED', 'CANCELLED'):
            output = provider_id(job.get('output_file'))
            responses = {}
            if output:
                downloaded = self.download(output)
                if downloaded is None:
                    self.save()
                    return
                responses = downloaded
            elif job.get('succeeded_requests'):
                self.save()
                return
            if errors := provider_id(job.get('error_file')):
                responses = {**(self.download(errors) or {}), **responses}
            self.finish(responses)
        else:
            self.save()

    def download(self, file_id: str) -> dict[str, Any] | None:
        status, raw = api_request(f'{FILES}/{file_id}/content', self.key, limit=16 * 1024**2)
        if status != 200 or not raw:
            return None
        responses = {}
        for line in raw.splitlines():
            row = json_object(line)
            custom_id = row.get('custom_id')
            response = row.get('response')
            if isinstance(custom_id, str) and isinstance(response, dict):
                responses[custom_id] = response
        return responses

    def finish(self, responses: dict[str, Any]) -> None:
        for asset, entry in self.state['members'].items():
            for page in entry.pop('pages'):
                page.pop('body', None)
                response = responses.get(f'{asset}:{page["page"]}', {})
                status, reply = response.get('status_code'), response.get('body')
                if type(status) is not int:
                    entry['status'] = 'batch_unavailable'
                    continue
                entry['calls'].append({'page': page['page'], **call_usage(status, reply if isinstance(reply, dict) else {})})
                fields = normalize_reply(reply) if status == 200 and isinstance(reply, dict) else None
                if fields is None:
                    entry['status'] = 'batch_unavailable'
                else:
                    entry['readings'].append({**page, 'fields': fields})
        self.state.update(phase='finished', finished_at=self.now)
        self.save()
