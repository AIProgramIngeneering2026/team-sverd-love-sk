"""Read-only Open Library integration, independent of domain and storage."""
import asyncio
import os
import httpx


class CatalogError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class OpenLibraryAdapter:
    def __init__(self, base_url=None, *, attempt_timeout=1.0, total_timeout=3.0,
                 max_attempts=3, retry_delay=0.1):
        if min(attempt_timeout, total_timeout) <= 0 or max_attempts < 1 or retry_delay < 0:
            raise ValueError('Invalid retry policy')
        self.base_url = base_url or os.getenv('BOOKSCOUT_CATALOG_URL', 'https://openlibrary.org')
        self.attempt_timeout = attempt_timeout
        self.total_timeout = total_timeout
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay

    def search(self, *, isbn=None, title=None, budget=None):
        if bool(isbn) == bool(title):
            raise ValueError('Specify exactly one of isbn or title')
        return asyncio.run(self.search_async(isbn=isbn, title=title, budget=budget))

    async def search_async(self, *, isbn=None, title=None, budget=None):
        if bool(isbn) == bool(title):
            raise ValueError('Specify exactly one of isbn or title')
        params = {'isbn': isbn} if isbn else {'title': title}
        try:
            async with asyncio.timeout(min(self.total_timeout, budget) if budget is not None else self.total_timeout):
                async with httpx.AsyncClient(base_url=self.base_url, follow_redirects=False,
                                             trust_env=False) as client:
                    for attempt in range(self.max_attempts):
                        try:
                            async with asyncio.timeout(self.attempt_timeout):
                                response = await client.get('/search.json', params=params,
                                                            timeout=self.attempt_timeout)
                        except (TimeoutError, httpx.TimeoutException):
                            error = CatalogError('STORE_TIMEOUT', 'Catalog attempt timed out')
                        except httpx.TransportError:
                            error = CatalogError('STORE_UNAVAILABLE', 'Catalog transport failed')
                        else:
                            if response.status_code in {502, 503, 504}:
                                error = CatalogError('STORE_UNAVAILABLE', 'Temporary catalog failure')
                            else:
                                return self._decode(response)
                        if attempt + 1 == self.max_attempts:
                            raise error
                        await asyncio.sleep(self.retry_delay)
        except TimeoutError as exc:
            raise CatalogError('STORE_TIMEOUT', 'Catalog deadline exceeded') from exc

    @staticmethod
    def _decode(response):
        if response.status_code != 200:
            raise CatalogError('STORE_RESPONSE_INVALID', 'Unexpected HTTP status')
        if response.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
            raise CatalogError('STORE_RESPONSE_INVALID', 'Unexpected Content-Type')
        try:
            body = response.json()
        except ValueError as exc:
            raise CatalogError('STORE_RESPONSE_INVALID', 'Invalid JSON') from exc
        if not isinstance(body, dict) or not isinstance(body.get('docs'), list):
            raise CatalogError('STORE_RESPONSE_INVALID', 'Invalid docs')
        books = []
        for doc in body['docs']:
            if not isinstance(doc, dict) or not isinstance(doc.get('title'), str) or not doc['title'].strip():
                raise CatalogError('STORE_RESPONSE_INVALID', 'Missing book title')
            books.append({'title': doc['title']})
        return books
