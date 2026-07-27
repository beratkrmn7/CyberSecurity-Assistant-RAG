"""MITRE ATT&CK Enterprise STIX paketinden tehdit istihbaratı çeker.

MITRE, ATT&CK'i STIX 2.1 paketi olarak yayımlıyor. Paket ~53 MB ve 25 binden
fazla nesne içeriyor; bunların 21 bini ilişki. Hepsini chunk'a çevirmek hem
bilgi tabanını on binlerce satıra şişirir hem de aramayı gürültüyle doldurur.
Bu yüzden burada **seçim** yapılıyor ve seçim ölçütleri deterministik:

* Gruplar ve kampanyalar tamamen alınır (sayıca az, hepsi değerli).
* Teknikler ve yazılımlar, *gruplar tarafından kullanıldığı belgelenmiş*
  olanlar önceliklendirilerek sınırlanır. Hiçbir grubun kullanmadığı bir
  tekniğin "Lazarus hangi teknikleri kullanıyor" sorusuna katkısı yok.
* İlişkiler, en iyi belgelenmiş gruplar için tutulur.

Kullanımdan kaldırılmış (`x_mitre_deprecated`) ve geri çekilmiş (`revoked`)
nesneler her durumda atlanır: bunlar ATT&CK sitesinde de görünmüyor.
"""

import argparse
import os
import sys
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.http_fetch import FetchError, get_json, log, write_json_atomic

OUTPUT_PATH = os.path.join("data", "mitre_attack.json")

BASE_URL = "https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master"
INDEX_URL = f"{BASE_URL}/index.json"

DEFAULT_DOMAIN = "enterprise-attack"

# Chunk bütçesi hedefi 1500-3000 arası; ATT&CK'in payı ~700 chunk.
DEFAULT_MAX_TECHNIQUES = 200
DEFAULT_MAX_SOFTWARE = 120
DEFAULT_MAX_RELATIONSHIP_SOURCES = 40

# STIX nesne türü -> ATT&CK kavramı
GROUP_TYPE = "intrusion-set"
TECHNIQUE_TYPE = "attack-pattern"
CAMPAIGN_TYPE = "campaign"
SOFTWARE_TYPES = ("malware", "tool")


def attack_id(obj):
    """Nesnenin ATT&CK kimliği (G0032, T1566.001, S0002 ...). Yoksa None."""
    for reference in obj.get("external_references") or []:
        if reference.get("source_name") == "mitre-attack":
            return reference.get("external_id")
    return None


def attack_url(obj):
    for reference in obj.get("external_references") or []:
        if reference.get("source_name") == "mitre-attack":
            return reference.get("url")
    return None


def is_active(obj):
    """Geri çekilmiş / kullanımdan kaldırılmış nesneleri eler."""
    return not (obj.get("revoked") or obj.get("x_mitre_deprecated"))


def _tactics(obj):
    return [
        phase.get("phase_name")
        for phase in obj.get("kill_chain_phases") or []
        if phase.get("kill_chain_name") == "mitre-attack" and phase.get("phase_name")
    ]


def _parent_technique_id(technique_id):
    """T1566.001 -> T1566. Alt teknik değilse None."""
    if technique_id and "." in technique_id:
        return technique_id.split(".", 1)[0]
    return None


def parse_bundle(bundle):
    """STIX paketini kavram türlerine göre ayrıştırır.

    Dönen sözlük: groups / techniques / software / campaigns sözlükleri ve
    çözümlenmiş `uses` ilişkileri.
    """
    objects = bundle.get("objects") or []

    by_stix_id = {}
    groups, techniques, software, campaigns = {}, {}, {}, {}
    raw_relationships = []

    for obj in objects:
        obj_type = obj.get("type")

        if obj_type == "relationship":
            if obj.get("relationship_type") == "uses" and is_active(obj):
                raw_relationships.append(obj)
            continue

        if not is_active(obj):
            continue

        identifier = attack_id(obj)
        if not identifier:
            continue
        by_stix_id[obj.get("id")] = obj

        common = {
            "attack_id": identifier,
            "name": obj.get("name"),
            "description": (obj.get("description") or "").strip(),
            "url": attack_url(obj),
        }

        if obj_type == GROUP_TYPE:
            groups[identifier] = {**common, "aliases": obj.get("aliases") or []}
        elif obj_type == TECHNIQUE_TYPE:
            techniques[identifier] = {
                **common,
                "tactics": _tactics(obj),
                "platforms": obj.get("x_mitre_platforms") or [],
                "parent_id": _parent_technique_id(identifier),
                "is_subtechnique": bool(obj.get("x_mitre_is_subtechnique")),
            }
        elif obj_type in SOFTWARE_TYPES:
            software[identifier] = {
                **common,
                "aliases": obj.get("x_mitre_aliases") or obj.get("aliases") or [],
                "software_type": obj_type,
                "platforms": obj.get("x_mitre_platforms") or [],
            }
        elif obj_type == CAMPAIGN_TYPE:
            campaigns[identifier] = {**common, "aliases": obj.get("aliases") or []}

    relationships = _resolve_relationships(raw_relationships, by_stix_id, groups, campaigns)

    return {
        "groups": groups,
        "techniques": techniques,
        "software": software,
        "campaigns": campaigns,
        "relationships": relationships,
    }


def _resolve_relationships(raw_relationships, by_stix_id, groups, campaigns):
    """STIX referanslarını ATT&CK kimliklerine çevirir.

    Yalnızca grup/kampanya kaynaklı `uses` ilişkileri tutulur; hedef teknik ya
    da yazılım olmalı. Yazılım → teknik ilişkileri (ör. "bu malware şu tekniği
    kullanır") bilinçli olarak dışarıda: soru kümesi grup odaklı.
    """
    resolved = []
    for relationship in raw_relationships:
        source = by_stix_id.get(relationship.get("source_ref"))
        target = by_stix_id.get(relationship.get("target_ref"))
        if not source or not target:
            continue
        if source.get("type") not in (GROUP_TYPE, CAMPAIGN_TYPE):
            continue

        target_type = target.get("type")
        if target_type == TECHNIQUE_TYPE:
            target_kind = "technique"
        elif target_type in SOFTWARE_TYPES:
            target_kind = "software"
        else:
            continue

        source_id = attack_id(source)
        target_id = attack_id(target)
        if not source_id or not target_id:
            continue

        source_record = groups.get(source_id) or campaigns.get(source_id) or {}
        resolved.append(
            {
                "source_attack_id": source_id,
                "source_name": source.get("name"),
                "source_aliases": source_record.get("aliases") or [],
                "relationship_type": "uses",
                "target_attack_id": target_id,
                "target_name": target.get("name"),
                "target_kind": target_kind,
                "description": (relationship.get("description") or "").strip(),
            }
        )
    return resolved


def select(parsed, max_techniques, max_software, max_relationship_sources):
    """Bütçeye sığacak deterministik alt kümeyi seçer.

    Teknik ve yazılımlar, kaç grup ilişkisinde geçtiklerine göre sıralanır;
    eşitlikte ATT&CK kimliği karar verir, yani sıralama her çalışmada aynı.
    İlişkiler ise en çok belgelenmiş kaynaklardan tutulur.
    """
    technique_use = Counter()
    software_use = Counter()
    source_use = Counter()

    for relationship in parsed["relationships"]:
        source_use[relationship["source_attack_id"]] += 1
        if relationship["target_kind"] == "technique":
            technique_use[relationship["target_attack_id"]] += 1
        else:
            software_use[relationship["target_attack_id"]] += 1

    def _pick(records, usage, limit):
        ordered = sorted(
            records.values(),
            key=lambda r: (-usage.get(r["attack_id"], 0), r["attack_id"]),
        )
        return ordered[:limit] if limit else ordered

    ranked_sources = sorted(source_use.items(), key=lambda kv: (-kv[1], kv[0]))
    kept_sources = {
        source_id
        for source_id, _ in ranked_sources[: max_relationship_sources or len(ranked_sources)]
    }
    relationships = [
        r for r in parsed["relationships"] if r["source_attack_id"] in kept_sources
    ]

    return {
        "groups": sorted(parsed["groups"].values(), key=lambda r: r["attack_id"]),
        "techniques": _pick(parsed["techniques"], technique_use, max_techniques),
        "software": _pick(parsed["software"], software_use, max_software),
        "campaigns": sorted(parsed["campaigns"].values(), key=lambda r: r["attack_id"]),
        "relationships": sorted(
            relationships,
            key=lambda r: (r["source_attack_id"], r["target_kind"], r["target_attack_id"]),
        ),
    }


def fetch_version(domain, **kwargs):
    """index.json'dan alan adının en güncel sürümünü okur. Başarısızsa None."""
    try:
        index = get_json(INDEX_URL, **kwargs)
    except FetchError as e:
        log(f"  sürüm bilgisi alınamadı ({e}); devam ediliyor.", sys.stderr)
        return None

    wanted = domain.replace("-attack", "").lower()
    for collection in index.get("collections") or []:
        if wanted in (collection.get("name") or "").lower():
            versions = collection.get("versions") or []
            if versions:
                return versions[0].get("version")
    return None


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--domain", default=DEFAULT_DOMAIN,
        choices=("enterprise-attack", "mobile-attack", "ics-attack"),
        help=f"ATT&CK alanı (varsayılan: {DEFAULT_DOMAIN}).",
    )
    parser.add_argument(
        "--max-techniques", type=int, default=DEFAULT_MAX_TECHNIQUES,
        help=f"Saklanacak teknik sayısı; 0 = tamamı (varsayılan: {DEFAULT_MAX_TECHNIQUES}).",
    )
    parser.add_argument(
        "--max-software", type=int, default=DEFAULT_MAX_SOFTWARE,
        help=f"Saklanacak yazılım sayısı; 0 = tamamı (varsayılan: {DEFAULT_MAX_SOFTWARE}).",
    )
    parser.add_argument(
        "--max-relationship-sources", type=int, default=DEFAULT_MAX_RELATIONSHIP_SOURCES,
        help="İlişkileri saklanacak grup/kampanya sayısı; 0 = tamamı "
             f"(varsayılan: {DEFAULT_MAX_RELATIONSHIP_SOURCES}).",
    )
    parser.add_argument("--retries", type=int, default=4, help="Yeniden deneme sayısı.")
    parser.add_argument("--timeout", type=float, default=180, help="İstek zaman aşımı (sn).")
    parser.add_argument(
        "--output", default=OUTPUT_PATH, help=f"Çıktı dosyası (varsayılan: {OUTPUT_PATH})."
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    url = f"{BASE_URL}/{args.domain}/{args.domain}.json"
    log(f"ATT&CK STIX paketi indiriliyor: {url}")
    log("  (paket ~50 MB, indirmesi birkaç dakika sürebilir)")

    try:
        bundle = get_json(url, retries=args.retries, timeout=args.timeout)
    except FetchError as e:
        log(f"HATA: {e}", sys.stderr)
        log("Mevcut çıktı dosyasına dokunulmadı.", sys.stderr)
        return 1

    version = fetch_version(args.domain, retries=2, timeout=30)

    parsed = parse_bundle(bundle)
    log(
        "Paket ayrıştırıldı: "
        f"{len(parsed['groups'])} grup, {len(parsed['techniques'])} teknik, "
        f"{len(parsed['software'])} yazılım, {len(parsed['campaigns'])} kampanya, "
        f"{len(parsed['relationships'])} kullanım ilişkisi"
    )

    if not parsed["groups"] or not parsed["techniques"]:
        log("HATA: pakette grup ya da teknik bulunamadı; dosya yazılmadı.", sys.stderr)
        return 1

    selected = select(
        parsed, args.max_techniques, args.max_software, args.max_relationship_sources
    )

    payload = {
        "source": "mitre-attack",
        "source_url": url,
        "attack_version": version,
        "domain": args.domain,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "counts": {key: len(value) for key, value in selected.items()},
        **selected,
    }
    write_json_atomic(args.output, payload)

    log(f"\nTamamlandı (ATT&CK {version or 'sürümü bilinmiyor'}) -> {args.output}")
    for key, value in payload["counts"].items():
        log(f"  {key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
