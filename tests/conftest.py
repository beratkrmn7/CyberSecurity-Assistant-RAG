"""Ortak test yapılandırması.

Testler çalışma maliyetine göre üç gruba ayrılır:

  işaretsiz        saf fonksiyonlar — model ya da veritabanı gerekmez,
                   milisaniyeler sürer
  @pytest.mark.db  dolu bir `knowledge_base.db` gerektirir
  @pytest.mark.model
                   Foundry Local modellerini yükler; ilk çalıştırmada
                   dakikalar sürebilir

Gerekli koşul sağlanmıyorsa test **atlanır**, başarısız olmaz. Böylece modelleri
indirmemiş biri de birim testlerini çalıştırabilir:

    pytest                     # her şey (koşulu olmayanlar atlanır)
    pytest -m "not model"      # hızlı tur
    pytest -m model            # yalnızca uçtan uca retrieval
"""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# `server` modülünü import etmek 2.7 GB'lık modeli yüklememeli. Sunucu bu
# değişkeni *çalışma anında* okuduğu için burada, herhangi bir test modülü
# import edilmeden önce ayarlanıyor. `setdefault` değil düz atama: testler
# dışarıdan gelen bir ayara göre davranış değiştirmemeli.
os.environ["PRELOAD_MODELS"] = "false"


def _db_ready():
    """Veritabanı var ve içinde chunk var mı?"""
    from src.rag_core import DB_PATH

    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] > 0
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _models_ready():
    """Her iki Foundry Local modeli de diskte mi? (yükleme yapmaz)"""
    try:
        from src.rag_core import models_ready

        ok, _ = models_ready()
        return ok
    except Exception:
        return False


def pytest_configure(config):
    config.addinivalue_line("markers", "db: dolu bir knowledge_base.db gerektirir")
    config.addinivalue_line("markers", "model: Foundry Local modellerini gerektirir (yavaş)")


def pytest_collection_modifyitems(config, items):
    # Kontroller pahalı olabildiği için oturumda en fazla bir kez çalıştırılır.
    checked = {}

    for item in items:
        for marker, probe, reason in (
            ("db", _db_ready, "knowledge_base.db boş veya yok — python scripts/ingest_data.py"),
            ("model", _models_ready, "Foundry Local modelleri yok — python scripts/download_models.py"),
        ):
            if marker not in item.keywords:
                continue
            if marker not in checked:
                checked[marker] = probe()
            if not checked[marker]:
                item.add_marker(pytest.mark.skip(reason=reason))
