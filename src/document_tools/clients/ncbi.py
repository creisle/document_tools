import os
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import requests
import requests_cache
from biomed_article_converter import split_articles_from_pubmed_xml
from requests_cache.models.response import BaseResponse
from urllib3.response import HTTPResponse

from ..cache import setup_cached_session
from ..config import CACHE_DATA_DIR, HTTP_CACHE_FILE

CACHE_FILE = str(HTTP_CACHE_FILE)
EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
LITVAR_URL = "https://www.ncbi.nlm.nih.gov/research/litvar2-api"
ONE_DAY = 60 * 60 * 24
BASE_DATA_FOLDER = str(CACHE_DATA_DIR)


DEFAULT_SESSION = setup_cached_session(
    cache_name=CACHE_FILE,
    urls_expire_after={
        "https://eutils.ncbi.nlm.nih.gov/*": requests_cache.NEVER_EXPIRE,
        "https://www.ncbi.nlm.nih.gov/pmc/utils/oa*": requests_cache.NEVER_EXPIRE,
        "https://ftp.ncbi.nlm.nih.gov/*": requests_cache.NEVER_EXPIRE,
        "https://api.elsevier.com/*": requests_cache.NEVER_EXPIRE,
        f"{LITVAR_URL}/*": ONE_DAY,
    },
    cache_control=False,
    cacheable_methods=["GET", "POST", "HEAD"],
    allowable_codes=(200, 404),
    ignored_parameters=None,  # ignores the PMCIDs otherwise for stupid reasons # type: ignore
    match_headers=False,
)

if "NCBI_API_KEY" in os.environ:
    DEFAULT_SESSION.headers.update({"api-key": os.environ["NCBI_API_KEY"]})


def split_xml_article_sets(resp):
    """
    Given a batch XML request, split the article-set into separate XML
    """
    parsed = urlparse(resp.request.url)
    query_params: dict = parse_qs(parsed.query)  # pyright: ignore[reportArgumentType]
    if "retmode" in query_params:
        assert query_params["retmode"][0] == "xml"

    return split_articles_from_pubmed_xml(resp.content)


def mock_cache_from_article_set_resp(resp: BaseResponse, session=DEFAULT_SESSION):
    """
    Given a batch XML request, split the article-set into separate XML and manually set the cache so that
    if that url for an individual article is made later it is already cached
    """

    parsed = urlparse(resp.request.url)
    query_params: dict = parse_qs(parsed.query)  # pyright: ignore[reportArgumentType]

    if "retmode" in query_params:
        assert query_params["retmode"][0] == "xml"
    base_url = parsed._replace(query="", fragment="").geturl()

    # NCBI PMC returns articles inside an <article-set> root or as direct children
    articles = split_xml_article_sets(resp)
    for article_id, xml_string in articles.items():
        # Construct the individual endpoint URL you plan to hit in the future

        req = requests.Request(
            "GET", base_url, params={"db": query_params["db"], "id": article_id, "retmode": "xml"}
        )

        prepared_request = req.prepare()
        # Create a mock HTTP response object using requests-cache internal tools
        mock_response = requests.Response()
        mock_response.url = req.url  # pyright: ignore[reportAttributeAccessIssue]
        mock_response.status_code = 200
        mock_response._content = xml_string.encode("utf-8")  # Cache saves raw bytes
        mock_response.request = prepared_request
        # FIX: Build a mock raw stream wrapper so requests-cache doesn't crash on NoneType
        mock_response.raw = HTTPResponse(
            body=BytesIO(mock_response._content),
            preload_content=False,
            request_url=prepared_request.url,  # Injects the expected attribute
        )

        # Manually save this response directly into the cache database
        session.cache.save_response(mock_response)
