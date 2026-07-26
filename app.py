import os

import streamlit as st

from src.rag_core import (
    ModelNotReadyError,
    batch_stream,
    get_available_severities,
    get_available_sources,
    get_manager_and_clients,
    ingest_single_pdf,
    prepare_query,
    stream_completion,
)

st.set_page_config(
    page_title="Siber Güvenlik Asistanı",
    page_icon="🛡️",
    layout="wide",
)

st.title("🛡️ Siber Güvenlik RAG Asistanı")
st.caption(
    "CVE veritabanı ve tehdit istihbarat raporlarını sorgula — "
    "tamamen yerel, internet bağlantısı gerekmez."
)


# Modelleri yalnızca bir kez yükle. Asıl önbellek rag_core içindeki modül
# seviyesindeki singleton; buradaki sarmalayıcı sadece Streamlit'e spinner
# gösterme imkânı veriyor.
@st.cache_resource(show_spinner="Yapay zeka modelleri yükleniyor (bir kez beklenecek)...")
def warm_up_models():
    get_manager_and_clients()
    return True


def guard_models():
    """Modeller hazır değilse ham stack trace yerine anlaşılır bir mesaj göster."""
    try:
        warm_up_models()
    except ModelNotReadyError as e:
        st.error("Modeller hazır değil, bu yüzden soru yanıtlanamıyor.")
        st.code(str(e), language="text")
        st.info(
            "Modelleri indirmek için ayrı bir terminalde şunu çalıştır:\n\n"
            "`python scripts/download_models.py`\n\n"
            "İndirme bittikten sonra bu sayfayı yenile."
        )
        st.stop()


with st.sidebar:
    st.header("PDF Yükle")
    uploaded_file = st.file_uploader("Yeni CTI / Rapor Ekle", type=["pdf"])
    if uploaded_file is not None:
        guard_models()
        save_path = os.path.join("data", "reports", uploaded_file.name)
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        with open(save_path, "wb") as f:
            f.write(uploaded_file.getbuffer())

        with st.spinner(f"{uploaded_file.name} işleniyor..."):
            added = ingest_single_pdf(save_path)
        st.success(f"'{uploaded_file.name}' eklendi ({added} chunk).")

    st.markdown("---")
    st.header("Filtreler")
    try:
        all_severities = get_available_severities()
        all_sources = get_available_sources()
    except Exception:
        all_severities, all_sources = [], []

    selected_severities = st.multiselect("Severity", all_severities, default=[])
    if selected_severities:
        st.caption(
            "Severity seçiliyken PDF raporları aramaya dahil edilmez "
            "(PDF chunk'larının severity değeri yoktur)."
        )
    selected_sources = st.multiselect("Kaynak", all_sources, default=[])
    st.caption("Boş bırakılırsa filtre uygulanmaz.")

    st.markdown("---")
    st.header("Ayarlar")
    show_sources = st.toggle("Kaynakları göster", value=True)
    stream_output = st.toggle(
        "Cevabı akış halinde göster",
        value=True,
        help="Açıkken ilk kelimeler ~6 sn'de görünür. Kapalıyken cevap tamamlanınca "
        "tek seferde gelir — bekleme aynı, ama yazılışını izlemezsin.",
    )

    st.markdown("---")
    st.markdown("**Örnek sorular:**")
    examples = [
        "Apache'yi etkileyen kritik zafiyetler neler?",
        "Lazarus grubu hangi teknikleri kullanıyor?",
        "Kritik seviyeli Windows zafiyetleri neler?",
        "Fidye yazılımı saldırılarında kullanılan CVE'ler?",
    ]
    for ex in examples:
        if st.button(ex, use_container_width=True):
            st.session_state["query"] = ex

# Sohbet geçmişi
if "messages" not in st.session_state:
    st.session_state.messages = []

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.write(msg["content"])

query = st.chat_input("Bir zafiyet veya tehdit hakkında sor...")
if "query" in st.session_state:
    query = st.session_state.pop("query")

if query:
    guard_models()

    st.session_state.messages.append({"role": "user", "content": query})
    with st.chat_message("user"):
        st.write(query)

    with st.chat_message("assistant"):
        with st.spinner("İlgili kayıtlar aranıyor..."):
            prepared = prepare_query(
                query,
                chat_history=st.session_state.messages[:-1],
                severities=selected_severities,
                sources=selected_sources,
                previous_chunks=st.session_state.get("last_chunks"),
            )

        if prepared["ready"]:
            # Takip sorusu eşiğin altına düşerse bu turun chunk'larına dönebilmek için sakla
            st.session_state["last_chunks"] = prepared["chunks"]
            if stream_output:
                # Akış halinde yaz: ilk kelimeler ~6 sn'de görünür. batch_stream
                # token'ları toplayıp render sayısını düşürür, yoksa her token için
                # tüm metin yeniden render edilip akış sürünüyor gibi görünüyor.
                answer = st.write_stream(
                    batch_stream(stream_completion(prepared["messages"]))
                )
            else:
                with st.spinner("Cevap üretiliyor..."):
                    answer = "".join(stream_completion(prepared["messages"])).strip()
                st.write(answer)
        else:
            answer = prepared["answer"]
            st.write(answer)

        if show_sources and prepared["sources"]:
            st.markdown("---")
            st.caption("📎 Kullanılan kaynaklar:")
            for src in prepared["sources"]:
                sev = f" | Severity: `{src['severity']}`" if src["severity"] else ""
                st.caption(f"• **{src['source']}** — {src['id']}{sev} (skor: {src['score']})")

    st.session_state.messages.append({"role": "assistant", "content": answer})
