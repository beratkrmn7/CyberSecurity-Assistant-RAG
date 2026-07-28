"""Normalize edilmiş kayıtlardan RAG chunk'ları üretir.

İndiriciler (`scripts/fetch_*.py`) ağdan veri çekip **normalize edilmiş JSON**
yazar; bu modül o JSON'u arama yapılabilir metne çevirir. Ayrım bilinçli:

* Chunk metnini üretmek ağ ya da model gerektirmiyor, dolayısıyla saf fonksiyon
  olarak test edilebiliyor.
* İndirme bir kez yapılıp tekrar tekrar ingest edilebiliyor; metin biçimi
  değiştiğinde NVD'yi yeniden çekmek gerekmiyor.

Her chunk şu sözlükle temsil edilir::

    {"source", "source_id", "severity", "source_type", "text", "metadata", "uid"}

`source` arayüzdeki kaynak filtresinde görünen ad, `source_type` ise kategori
(değerlendirme ve raporlama bunu kullanır).
"""

from src.knowledge_base import (
    SOURCE_TYPE_ATTACK,
    SOURCE_TYPE_KEV,
    SOURCE_TYPE_NVD,
    record_uid,
)

SOURCE_NVD = "nvd"
SOURCE_KEV = "cisa-kev"
SOURCE_ATTACK_GROUP = "mitre-attack-group"
SOURCE_ATTACK_TECHNIQUE = "mitre-attack-technique"
SOURCE_ATTACK_SOFTWARE = "mitre-attack-software"
SOURCE_ATTACK_CAMPAIGN = "mitre-attack-campaign"
SOURCE_ATTACK_RELATIONSHIP = "mitre-attack-relationship"

# Uzun açıklamalar prompt bütçesini yiyor. TOP_K=2 ile iki chunk bağlama
# giriyor; her biri birkaç bin karakter olursa 4B model bağlamı sindiremiyor.
MAX_DESCRIPTION_CHARS = 1200

# Bir ilişki chunk'ına en fazla kaç ilişki sığar. Lazarus gibi gruplar 100'den
# fazla tekniğe bağlı; hepsini tek chunk'a koymak hem bağlamı şişirir hem de
# embedding'i "her şeyden biraz" hâline getirip aramayı körleştirir.
RELATIONS_PER_CHUNK = 20


def _clip(text, limit=MAX_DESCRIPTION_CHARS):
    """Uzun metni cümle sınırına yakın bir yerden keser."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # Son cümlenin ortasında kesmemek için geriye doğru en yakın nokta aranır.
    stop = max(cut.rfind(". "), cut.rfind(".\n"))
    if stop > limit * 0.6:
        cut = cut[: stop + 1]
    return cut.rstrip() + " [...]"


def _line(label, value):
    """Değer boşsa satırı hiç üretme — boş `Severity:` satırı gürültüden ibaret."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in value if v)
        if not value:
            return None
    return f"{label}: {value}"


def _block(lines, body=None):
    text = "\n".join(line for line in lines if line)
    if body:
        text += "\n\n" + body
    return text.strip()


# ── NVD ──────────────────────────────────────────────────────────
def nvd_chunk(record):
    """Tek bir normalize CVE kaydından chunk üretir. Açıklama ya da ID yoksa None."""
    description = (record.get("description") or "").strip()
    cve_id = record.get("cve_id")
    if not description or not cve_id:
        return None

    vendors = record.get("vendors") or []
    products = record.get("products") or []
    affected = [f"{v} {p}".strip() for v, p in zip(vendors, products)]
    # Satıcı/ürün listeleri farklı uzunlukta olabilir; eşleşmeyen kuyruk da
    # bilgi taşıyor, atmıyoruz.
    affected.extend(products[len(vendors):])

    cvss = record.get("cvss_score")
    vector = record.get("cvss_vector")
    lines = [
        _line("CVE ID", cve_id),
        _line("Severity", record.get("severity")),
        _line("CVSS", f"{cvss} ({vector})" if cvss is not None and vector else cvss),
        _line("CWE", record.get("cwe")),
        _line("Published", record.get("published")),
        _line("Last modified", record.get("last_modified")),
        _line("Affected", sorted({a for a in affected if a})[:8]),
        _line("References", (record.get("references") or [])[:3]),
    ]

    return {
        "source": SOURCE_NVD,
        "source_id": cve_id,
        "severity": record.get("severity"),
        "source_type": SOURCE_TYPE_NVD,
        "text": _block(lines, _clip(description)),
        "metadata": {
            "cve_id": cve_id,
            "cvss_score": cvss,
            "cvss_vector": vector,
            "cvss_version": record.get("cvss_version"),
            "cwe": record.get("cwe") or [],
            "published": record.get("published"),
            "last_modified": record.get("last_modified"),
            "vuln_status": record.get("vuln_status"),
            "references": (record.get("references") or [])[:10],
            "vendors": vendors,
            "products": products,
        },
        "uid": record_uid(SOURCE_NVD, cve_id),
    }


def nvd_chunks(records):
    """CVE kayıtlarını chunk'lara çevirir; aynı CVE ID'si bir kez geçer."""
    seen = set()
    out = []
    for record in records:
        chunk = nvd_chunk(record)
        if chunk is None or chunk["source_id"] in seen:
            continue
        seen.add(chunk["source_id"])
        out.append(chunk)
    return out


# ── CISA KEV ─────────────────────────────────────────────────────
def kev_chunk(record, nvd_by_id=None):
    """KEV kaydından chunk üretir; NVD'de karşılığı varsa severity ile zenginleştirir.

    KEV kayıtları NVD'den **bağımsız** olarak aranabilir kalır: birleştirme
    yalnızca severity/CVSS eklemek için, kaydın kendisi ayrı bir chunk olarak
    duruyor. "Fidye yazılımı kampanyalarında hangi CVE'ler kullanıldı"
    sorusunun rastgele NVD açıklamalarına değil bu kayıtlara düşmesi gerekiyor.
    """
    cve_id = record.get("cve_id")
    if not cve_id:
        return None

    ransomware = record.get("known_ransomware_campaign_use") or "Unknown"
    known_ransomware = str(ransomware).strip().lower() == "known"

    enriched = (nvd_by_id or {}).get(cve_id) or {}
    severity = enriched.get("severity")

    # "ransomware" sözcüğü metinde açıkça geçiyor: hibrit skorun sözcüksel
    # bileşeni bu chunk'ları fidye yazılımı sorularında öne çıkarıyor.
    ransomware_line = (
        "Known ransomware campaign use: Known — bu CVE, bilinen fidye yazılımı "
        "(ransomware) kampanyalarında kullanılmıştır."
        if known_ransomware
        else "Known ransomware campaign use: Unknown"
    )

    lines = [
        "Source: CISA KEV (Known Exploited Vulnerabilities Catalog)",
        _line("CVE ID", cve_id),
        _line("Vulnerability name", record.get("vulnerability_name")),
        _line("Vendor/Project", record.get("vendor_project")),
        _line("Product", record.get("product")),
        _line("Severity", severity),
        _line("CWE", record.get("cwes")),
        _line("Date added to KEV", record.get("date_added")),
        _line("Due date", record.get("due_date")),
        ransomware_line,
        _line("Required action", _clip(record.get("required_action"), 400)),
        _line("Notes", _clip(record.get("notes"), 300)),
    ]

    return {
        "source": SOURCE_KEV,
        "source_id": cve_id,
        "severity": severity,
        "source_type": SOURCE_TYPE_KEV,
        "text": _block(lines, _clip(record.get("short_description"))),
        "metadata": {
            "cve_id": cve_id,
            "vendor_project": record.get("vendor_project"),
            "product": record.get("product"),
            "vulnerability_name": record.get("vulnerability_name"),
            "date_added": record.get("date_added"),
            "due_date": record.get("due_date"),
            "known_ransomware_campaign_use": ransomware,
            "known_ransomware": known_ransomware,
            "cwes": record.get("cwes") or [],
            "notes": record.get("notes"),
            "nvd_enriched": bool(enriched),
            "cvss_score": enriched.get("cvss_score"),
        },
        "uid": record_uid(SOURCE_KEV, cve_id),
    }


def kev_chunks(records, nvd_records=None):
    """KEV kayıtlarını chunk'lara çevirir; `nvd_records` verilirse birleştirir."""
    nvd_by_id = {r.get("cve_id"): r for r in (nvd_records or []) if r.get("cve_id")}
    seen = set()
    out = []
    for record in records:
        chunk = kev_chunk(record, nvd_by_id)
        if chunk is None or chunk["source_id"] in seen:
            continue
        seen.add(chunk["source_id"])
        out.append(chunk)
    return out


# ── MITRE ATT&CK ─────────────────────────────────────────────────
def _attack_entity_chunk(record, source, kind_label):
    attack_id = record.get("attack_id")
    name = record.get("name")
    if not attack_id or not name:
        return None

    lines = [
        f"Source: MITRE ATT&CK {kind_label}",
        _line("ATT&CK ID", attack_id),
        _line("Name", name),
        _line("Aliases", record.get("aliases")),
        _line("Tactics", record.get("tactics")),
        _line("Platforms", record.get("platforms")),
        _line("Parent technique", record.get("parent_id")),
        _line("Software type", record.get("software_type")),
        _line("URL", record.get("url")),
    ]

    return {
        "source": source,
        "source_id": attack_id,
        "severity": None,
        "source_type": SOURCE_TYPE_ATTACK,
        "text": _block(lines, _clip(record.get("description"))),
        "metadata": {
            "attack_id": attack_id,
            "name": name,
            "aliases": record.get("aliases") or [],
            "tactics": record.get("tactics") or [],
            "platforms": record.get("platforms") or [],
            "parent_id": record.get("parent_id"),
            "url": record.get("url"),
            "kind": kind_label,
        },
        "uid": record_uid(source, attack_id),
    }


def attack_entity_chunks(records, source, kind_label):
    """Grup/teknik/yazılım/kampanya kayıtlarını chunk'lara çevirir."""
    seen = set()
    out = []
    for record in records:
        chunk = _attack_entity_chunk(record, source, kind_label)
        if chunk is None or chunk["source_id"] in seen:
            continue
        seen.add(chunk["source_id"])
        out.append(chunk)
    return out


def attack_relationship_chunks(relationships, per_chunk=RELATIONS_PER_CHUNK):
    """Grup → teknik / grup → yazılım ilişkilerini gruplanmış chunk'lara çevirir.

    İlişki başına bir chunk üretmek 20 binden fazla satır demek olurdu ve tek
    başına "G0032 uses T1566" cümlesi arama için de zayıf. Bunun yerine kaynak
    varlık (grup/kampanya) ve hedef türü başına gruplanıp `per_chunk`'lık
    parçalara bölünüyor: her chunk grubun adını, takma adlarını ve o partideki
    hedeflerin kimliklerini birlikte taşıyor.

    Sıralama deterministik (kaynak ID, hedef türü, hedef ID) — aynı girdi aynı
    chunk'ları, dolayısıyla aynı `chunk_uid`'leri üretir.
    """
    buckets = {}
    for rel in relationships:
        source_id = rel.get("source_attack_id")
        target_id = rel.get("target_attack_id")
        if not source_id or not target_id:
            continue
        key = (source_id, rel.get("target_kind") or "entity")
        bucket = buckets.setdefault(
            key,
            {
                "name": rel.get("source_name"),
                "aliases": rel.get("source_aliases") or [],
                "items": [],
            },
        )
        bucket["items"].append(rel)

    out = []
    for (source_id, target_kind), bucket in sorted(buckets.items()):
        items = sorted(bucket["items"], key=lambda r: r.get("target_attack_id") or "")
        total = len(items)
        parts = [items[i : i + per_chunk] for i in range(0, total, per_chunk)]

        for part_no, part in enumerate(parts, start=1):
            suffix = f"-{part_no}" if len(parts) > 1 else ""
            full_id = f"{source_id}-{target_kind}{suffix}"

            header = [
                "Source: MITRE ATT&CK relationships",
                _line("Group/Campaign ATT&CK ID", source_id),
                _line("Name", bucket["name"]),
                _line("Aliases", bucket["aliases"]),
                _line("Relationship", f"uses {target_kind}"),
                _line("Count", f"{total} ({target_kind})"),
            ]
            body_lines = []
            for rel in part:
                entry = f"- {rel.get('target_attack_id')} {rel.get('target_name')}"
                evidence = _clip(rel.get("description"), 220)
                if evidence:
                    entry += f" — {evidence}"
                body_lines.append(entry)

            out.append(
                {
                    "source": SOURCE_ATTACK_RELATIONSHIP,
                    "source_id": full_id,
                    "severity": None,
                    "source_type": SOURCE_TYPE_ATTACK,
                    "text": _block(header, "\n".join(body_lines)),
                    "metadata": {
                        "attack_id": source_id,
                        "name": bucket["name"],
                        "aliases": bucket["aliases"],
                        "relationship_type": "uses",
                        "target_kind": target_kind,
                        "target_ids": [r.get("target_attack_id") for r in part],
                        "total_targets": total,
                        "part": part_no,
                        "parts": len(parts),
                    },
                    "uid": record_uid(SOURCE_ATTACK_RELATIONSHIP, full_id),
                }
            )
    return out


def attack_chunks(data, per_chunk=RELATIONS_PER_CHUNK):
    """ATT&CK verisinin tamamını chunk listesine çevirir."""
    chunks = []
    chunks += attack_entity_chunks(data.get("groups") or [], SOURCE_ATTACK_GROUP, "group")
    chunks += attack_entity_chunks(
        data.get("techniques") or [], SOURCE_ATTACK_TECHNIQUE, "technique"
    )
    chunks += attack_entity_chunks(
        data.get("software") or [], SOURCE_ATTACK_SOFTWARE, "software"
    )
    chunks += attack_entity_chunks(
        data.get("campaigns") or [], SOURCE_ATTACK_CAMPAIGN, "campaign"
    )
    chunks += attack_relationship_chunks(data.get("relationships") or [], per_chunk)
    return chunks
