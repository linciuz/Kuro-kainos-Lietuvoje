"""Temporary read-only operator source check for this branch."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import requests


@unittest.skipUnless(os.getenv('GITHUB_REF') == 'refs/heads/codex/fuelis-operator-directories',
                     "only running on the operator-directory branch")
class OperatorSourceTests(unittest.TestCase):
    def test_operator_contracts(self):
        def probe(url):
            try:
                if 'enefitvolt.com' in url:
                    name = url.split('/')[-1]
                    req = dict(findSitesInBounds={'filterByBounds':{'northEastLat':56.5,'northEastLng':26.9,
                        'southWestLat':53.8,'southWestLng':20.8}},findStationsBySiteId={'filterBySiteId':9994},
                        findStationsByIds={'filterByIds':[27225]})
                    r = requests.post(url,json=req[name],headers={"User-Agent":"Fuelis.lt/1.0 (+https://fuelis.lt/)"},timeout=(5,13))
                else:
                    r = requests.get(url, headers={"User-Agent": "Fuelis.lt/1.0 (+https://fuelis.lt/)"}, timeout=(5, 18))
                size = len(r.content)
                extra = ""
                if r.ok:
                    if 'json' in r.headers.get('Content-Type', ''):
                        d = r.json()
                        extra = len(d.get('data') or [])
                    else:
                        extra = [r.content.count(x) for x in (b'infoWindowHtml', b'<marker ', b'ignitisChargingMap')]
                print('[directory-check]', urlparse(url).hostname, urlparse(url).path, r.status_code, size, extra, flush=True)
            except Exception as e:
                print('[directory-check]', urlparse(url).hostname, type(e).__name__, flush=True)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(probe, [
                'https://account.enefitvolt.com/stationFacade/findSitesInBounds',
                'https://account.enefitvolt.com/stationFacade/findStationsBySiteId',
                'https://account.enefitvolt.com/stationFacade/findStationsByIds',
            ]))
