"""Create resume-grounded CV and cover-letter drafts from a public job URL."""
import argparse
import ipaddress
import json
import re
import socket
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from agent import clean
from dashboard import create_job_document


MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
REDIRECT_CODES = {301, 302, 303, 307, 308}
ATS_HOSTS = (
    'greenhouse.io', 'lever.co', 'ashbyhq.com', 'myworkdayjobs.com',
)


def validate_public_url(url):
    parsed = urlparse(url)
    hostname = parsed.hostname
    if parsed.scheme != 'https' or not hostname or parsed.username or parsed.password:
        raise ValueError('Provide a public HTTPS job-posting URL')
    if hostname == 'localhost' or hostname.endswith(('.localhost', '.local', '.internal')):
        raise ValueError('Local and internal hostnames are not allowed')

    try:
        addresses = {
            ipaddress.ip_address(result[4][0].split('%')[0])
            for result in socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        }
    except (OSError, ValueError) as exc:
        raise ValueError(f'Could not resolve job-site hostname: {hostname}') from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError('Job URL must resolve only to public IP addresses')
    return parsed


def fetch_html(url):
    for redirect_count in range(MAX_REDIRECTS + 1):
        validate_public_url(url)
        response = requests.get(
            url,
            headers={'User-Agent': 'PersonalJobSearchAgent/0.1'},
            timeout=(10, 30),
            allow_redirects=False,
            stream=True,
        )
        try:
            if response.status_code in REDIRECT_CODES:
                location = response.headers.get('Location')
                if not location or redirect_count == MAX_REDIRECTS:
                    raise ValueError('Job page redirected too many times or omitted its redirect target')
                url = urljoin(url, location)
                continue
            response.raise_for_status()
            content_type = response.headers.get('Content-Type', '').lower()
            if content_type and 'html' not in content_type and 'xhtml' not in content_type:
                raise ValueError('The job URL did not return an HTML page')

            chunks = []
            total_bytes = 0
            for chunk in response.iter_content(chunk_size=65536):
                total_bytes += len(chunk)
                if total_bytes > MAX_PAGE_BYTES:
                    raise ValueError('Job page is too large to process')
                chunks.append(chunk)
            encoding = response.encoding or 'utf-8'
            return b''.join(chunks).decode(encoding, errors='replace'), response.url
        finally:
            response.close()
    raise ValueError('Could not load the job page')


def himalayas_api_url(url):
    parsed = validate_public_url(url)
    if parsed.hostname not in {'himalayas.app', 'www.himalayas.app'}:
        return None
    match = re.fullmatch(r'/companies/([a-z0-9-]+)/jobs/([a-z0-9-]+)/?', parsed.path, re.IGNORECASE)
    if not match:
        return None
    company_slug, job_slug = match.groups()
    return f'https://himalayas.app/jobs/api/companies/{company_slug}/jobs/{job_slug}'


def fetch_himalayas_job(url):
    api_url = himalayas_api_url(url)
    if not api_url:
        return None
    response = requests.get(
        api_url,
        headers={'User-Agent': 'PersonalJobSearchAgent/0.1'},
        timeout=(10, 30),
        allow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    record = payload.get('job') if isinstance(payload, dict) else None
    if not isinstance(record, dict):
        raise ValueError('Himalayas did not return a job record for this URL')

    title = clean(record.get('title', ''))
    company = clean(record.get('companyName', ''))
    description = clean(record.get('description', ''))
    excerpt = clean(record.get('excerpt', ''))
    if len(description) < 300 and excerpt and excerpt not in description:
        description = f'{description}\n{excerpt}'.strip()
    description = description[:24000]
    if not title or not company or len(description) < 300:
        raise ValueError('Himalayas returned incomplete job details for this posting')
    return {'title': title, 'company': company, 'description': description}


def find_job_posting(value):
    if isinstance(value, list):
        for item in value:
            posting = find_job_posting(item)
            if posting:
                return posting
    elif isinstance(value, dict):
        types = value.get('@type', [])
        if isinstance(types, str):
            types = [types]
        if 'JobPosting' in types:
            return value
        for child in value.values():
            posting = find_job_posting(child)
            if posting:
                return posting
    return None


def meta_content(soup, key, attribute='property'):
    tag = soup.find('meta', attrs={attribute: key})
    return clean(tag.get('content', '')) if tag else ''


def company_from_url(url):
    parsed = urlparse(url)
    hostname = parsed.hostname or ''
    parts = [unquote(part) for part in parsed.path.split('/') if part]
    if any(hostname.endswith(ats_host) for ats_host in ATS_HOSTS):
        if parts:
            return parts[0].replace('-', ' ').replace('_', ' ').title()
        return ''

    labels = hostname.split('.')
    while labels and labels[0].lower() in {'www', 'jobs', 'careers', 'career'}:
        labels.pop(0)
    return labels[0].replace('-', ' ').title() if labels else ''


def extract_job(url, html):
    soup = BeautifulSoup(html, 'html.parser')
    posting = None
    for script in soup.find_all('script', attrs={'type': 'application/ld+json'}):
        try:
            posting = find_job_posting(json.loads(script.string or script.get_text()))
        except (json.JSONDecodeError, TypeError):
            continue
        if posting:
            break

    title = clean((posting or {}).get('title', ''))
    if not title:
        title = meta_content(soup, 'og:title') or clean(soup.title.get_text(' ', strip=True) if soup.title else '')

    organization = (posting or {}).get('hiringOrganization', {})
    company = clean(organization.get('name', '')) if isinstance(organization, dict) else ''
    company = company or meta_content(soup, 'og:site_name') or company_from_url(url)

    description = clean((posting or {}).get('description', ''))
    if len(description) < 300:
        selectors = (
            '[itemprop="description"]', '[data-qa="job-description"]',
            '[data-testid*="job-description"]', '[class*="job-description"]',
            '[id*="job-description"]', 'article', 'main',
        )
        candidates = [clean(str(element)) for selector in selectors for element in soup.select(selector)]
        if candidates:
            page_description = max(candidates, key=len)
            if len(page_description) > len(description):
                description = page_description

    description = description[:24000]
    if not title or not company or len(description) < 300:
        missing = [name for name, value in (
            ('job title', title), ('company name', company), ('job description', description if len(description) >= 300 else ''),
        ) if not value]
        raise ValueError(
            'Could not extract ' + ', '.join(missing) +
            ' from this page. Use a direct job-posting link that is publicly accessible.'
        )
    return {'title': title, 'company': company, 'description': description}


def main():
    parser = argparse.ArgumentParser(
        description='Create a tailored CV and cover letter from one public job-posting URL.'
    )
    parser.add_argument('url', help='HTTPS URL of the job posting')
    args = parser.parse_args()

    try:
        job = fetch_himalayas_job(args.url)
        if job is None:
            html, final_url = fetch_html(args.url)
            job = extract_job(final_url, html)
        print(f'Job: {job["title"]} at {job["company"]}')
        for document_type in ('cv', 'cover_letter'):
            filenames = create_job_document(job, document_type)
            print(f'Created: {filenames["markdown_filename"]}')
            print(f'Created: {filenames["pdf_filename"]}')
    except (OSError, requests.RequestException, ValueError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()