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

MAX_ASSETS = 16
FILL_SECONDS = 30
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
        if self.state.get('model') != model:
            self.state = {}

    def member(self, asset: str) -> dict[str, Any] | None:
        members: dict[str, dict[str, Any]] = self.state.get('members', {})
        return members.get(asset)

    @property
    def finished(self) -> bool:
        return self.state.get('phase') == 'finished'

    @property
    def receipt(self) -> str:
        value: str = self.state['id']
        return value

    @property
    def can_add(self) -> bool:
        return self.state.get('phase', 'collecting') == 'collecting' and len(self.state.get('members', {})) < MAX_ASSETS

    def save(self) -> None:
        atomic_write(self.path, json.dumps(self.state, separators=(',', ':')))

    def add(self, asset: str, entry: dict[str, Any]) -> None:
        if not self.state:
            self.state = {'id': uuid4().hex, 'model': self.model, 'members': {},
                          'phase': 'collecting', 'next_at': self.now + FILL_SECONDS}
        self.state['members'][asset] = entry
        self.save()

    def advance(self, needed: Callable[[str, dict[str, Any], str], bool]) -> None:
        if not self.state:
            return
        phase = self.state['phase']
        members = self.state['members']
        if phase == 'finished' and self.now >= self.state['finished_at'] + JOB_SECONDS:
            self.state = {}
            self.save()
            return
        if phase == 'collecting' and (not self.key or (self.can_add and self.now < self.state['next_at'])):
            return
        if phase in ('collecting', 'finished'):
            remaining = {asset: entry for asset, entry in members.items()
                         if needed(asset, entry, self.state['id'] if phase == 'finished' else '')}
            if remaining != members:
                if remaining:
                    self.state['members'] = remaining
                else:
                    self.state = {}
                self.save()
            if not self.state:
                return
        if phase == 'finished':
            return
        if phase == 'collecting':
            self.submit()
            return
        if self.now >= self.state['expires_at']:
            self.finish({})
        elif self.key and self.now >= self.state['next_at']:
            self.poll()

    def submit(self) -> None:
        lines = [json.dumps({'custom_id': f'{asset}:{page["page"]}', 'body': page['body']})
                 for asset, entry in self.state['members'].items() for page in entry['pages']]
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
            self.save()
            return
        status, raw = api_request(f'{JOBS}/{job_id}', self.key)
        job = json_object(raw)
        if status == 404 or job.get('status') in ('FAILED', 'TIMEOUT_EXCEEDED', 'CANCELLED'):
            self.finish({})
        elif job.get('status') == 'SUCCESS':
            output = provider_id(job.get('output_file'))
            if output:
                status, raw = api_request(f'{FILES}/{output}/content', self.key, limit=4 * 1024**2)
                if status == 200 and raw:
                    responses = {}
                    for line in raw.splitlines():
                        row = json_object(line)
                        custom_id = row.get('custom_id')
                        response = row.get('response')
                        if isinstance(custom_id, str) and isinstance(response, dict):
                            responses[custom_id] = response
                    self.finish(responses)
                    return
            elif not job.get('succeeded_requests'):
                self.finish({})
                return
            self.save()
        else:
            self.save()

    def finish(self, responses: dict[str, Any]) -> None:
        for asset, entry in self.state['members'].items():
            for page in entry.pop('pages'):
                page.pop('body', None)
                response = responses.get(f'{asset}:{page["page"]}', {})
                status, reply = response.get('status_code'), response.get('body')
                if type(status) is not int or not isinstance(reply, dict):
                    entry['status'] = 'batch_unavailable'
                    continue
                entry['calls'].append({'page': page['page'], **call_usage(status, reply)})
                fields = normalize_reply(reply) if status == 200 else None
                if fields is None:
                    entry['status'] = 'batch_unavailable'
                else:
                    entry['readings'].append({**page, 'fields': fields})
        self.state.update(phase='finished', finished_at=self.now)
        self.save()
