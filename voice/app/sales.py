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


def valid_offer(offer):
    return (isinstance(offer, dict) and isinstance(offer.get('code'), str) and
            offer.get('segment') in SEGMENTS and type(offer.get('speed_mbps')) is int and
            offer['speed_mbps'] > 0 and 'monthly_rub' in offer and
            (offer['monthly_rub'] is None or
             (type(offer['monthly_rub']) is int and offer['monthly_rub'] >= 0)))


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
            offers = data['offers']
            if not isinstance(offers, list) or not all(valid_offer(offer) for offer in offers):
                return {'status': 'catalog_unavailable'}
            offers = [offer for offer in offers
                      if date.fromisoformat(offer.get('available_until', today)).isoformat() >= today]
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
    invalid_fields = [key for key, value, maximum in (
        ('budget_rub', budget, 50000), ('users', users, 100), ('devices', devices, 200),
    ) if key in args and (type(value) is not int or not 1 <= value <= maximum)]
    if not isinstance(activities, list) or not activities or any(activity not in ACTIVITIES for activity in activities):
        invalid_fields.append('activities')
    if invalid_fields:
        return {'status': 'needs_preferences', 'fields': invalid_fields}
    speed = 100
    if users is not None:
        speed = max(speed, users * (35 if '4k' in activities else 15))
    if devices is not None:
        speed = max(speed, devices * 8)
    if 'gaming' in activities and users is not None and users > 2:
        speed = max(speed, 150)
    fits = [offer for offer in offers if offer['monthly_rub'] is not None
            and (budget is None or offer['monthly_rub'] <= budget) and offer['speed_mbps'] >= speed]
    ranked = sorted(fits, key=lambda offer: (offer['monthly_rub'], -offer['speed_mbps']))
    if not ranked:
        return {'status': 'no_match', 'availability': availability, 'estimated_speed_mbps': speed,
                'alternatives': sorted(offers, key=lambda offer: (offer['monthly_rub'] is None, offer['monthly_rub'] or 0))[:2]}
    reason = 'Скорость подходит для указанной нагрузки.'
    if budget is not None:
        reason = 'Скорость подходит для указанной нагрузки, обычная ежемесячная цена укладывается в бюджет.'
    return {'status': 'recommended' if availability == 'available' else 'conditional', 'availability': availability,
            'offer': ranked[0], 'alternatives': ranked[1:3], 'estimated_speed_mbps': speed,
            'reason': reason}
