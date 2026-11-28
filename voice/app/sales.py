import json
import re
from datetime import date, timedelta
from pathlib import Path


CATALOG_PATH = Path(__file__).with_name('skynet_tariffs.json')
SEGMENTS = ('apartment', 'house', 'vyborg')
ACTIVITIES = ('work', 'video_calls', 'gaming', '4k', 'browsing')


def address_key(address):
    return ' '.join(re.findall(r'[а-яa-z0-9]+', address.casefold().replace('ё', 'е')))


def normalized_address(value):
    if isinstance(value, str) and 5 <= len(value.strip()) <= 250:
        return address_key(value)
    return ''


class Catalog:
    def __init__(self, catalog_path=None, coverage_path=None):
        self.path = Path(catalog_path) if catalog_path else CATALOG_PATH
        self.coverage_path = Path(coverage_path) if coverage_path else None

    def coverage(self, address):
        if not address or self.coverage_path is None:
            return {'status': 'unknown'}
        try:
            index = json.loads(self.coverage_path.read_text())
            checked = date.fromisoformat(index['verified_on'])
            record = index['addresses'].get(address)
            if not date.today() - timedelta(days=7) <= checked <= date.today() or not isinstance(record, dict):
                return {'status': 'unknown'}
            codes = record.get('tariff_codes')
            if record.get('status') == 'available' and isinstance(codes, list) and codes and all(isinstance(code, str) for code in codes):
                return {'status': 'available', 'tariff_codes': codes}
            if record.get('status') == 'unavailable':
                return {'status': 'unavailable'}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return {'status': 'unknown'}

    def query(self, action, args):
        address = normalized_address(args.get('address'))
        coverage = self.coverage(address)
        if action == 'check_connection_availability':
            return coverage if address else {'status': 'address_required'}
        try:
            data = json.loads(self.path.read_text())
            checked = date.fromisoformat(data['verified_on'])
            if not date.today() - timedelta(days=30) <= checked <= date.today():
                return {'status': 'catalog_stale'}
            today = date.today().isoformat()
            offers = [offer for offer in data['offers'] if offer.get('available_until', today) >= today]
        except (OSError, ValueError, KeyError, TypeError):
            return {'status': 'catalog_unavailable'}
        segment = args.get('segment')
        if segment in SEGMENTS:
            offers = [offer for offer in offers if offer['segment'] == segment]
        elif action == 'recommend_tariff':
            return {'status': 'segment_required'}
        if coverage['status'] == 'available':
            offers = [offer for offer in offers if offer['code'] in coverage['tariff_codes']]
        if coverage['status'] == 'unavailable':
            return {'status': 'unavailable', 'availability': 'unavailable'}
        if action == 'get_tariffs':
            return {'status': 'found', 'availability': coverage['status'], 'offers': offers, 'verified_on': data['verified_on']}
        return recommend(offers, args, coverage['status'])


def recommend(offers, args, availability):
    budget, users, devices = (args.get(key) for key in ('budget_rub', 'users', 'devices'))
    activities = args.get('activities')
    if not (type(budget) is int and 1 <= budget <= 50000 and type(users) is int and 1 <= users <= 100 and
            type(devices) is int and 1 <= devices <= 200 and isinstance(activities, list) and activities and
            all(activity in ACTIVITIES for activity in activities)):
        return {'status': 'needs_preferences'}
    speed = max(100, users * (35 if '4k' in activities else 15), devices * 8)
    if 'gaming' in activities and users > 2:
        speed = max(speed, 150)
    if availability == 'unknown' and not normalized_address(args.get('address')):
        return {'status': 'address_required'}
    fits = [offer for offer in offers if offer.get('monthly_rub') is not None and offer['monthly_rub'] <= budget]
    ranked = sorted(fits, key=lambda offer: (offer['speed_mbps'] < speed, offer['monthly_rub'], -offer['speed_mbps']))
    if not ranked or ranked[0]['speed_mbps'] < speed:
        return {'status': 'no_match', 'availability': availability, 'estimated_speed_mbps': speed,
                'alternatives': sorted(offers, key=lambda offer: (offer['monthly_rub'] is None, offer['monthly_rub'] or 0))[:2]}
    return {'status': 'recommended' if availability == 'available' else 'conditional', 'availability': availability,
            'offer': ranked[0], 'alternatives': ranked[1:3], 'estimated_speed_mbps': speed,
            'reason': 'Скорость подходит для указанной нагрузки, обычная ежемесячная цена укладывается в бюджет.'}
