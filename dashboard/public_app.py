import streamlit as st

st.set_page_config(
    page_title="Zippto Night Owl | Analytics",
    page_icon="🌙",
    layout="wide",
)

st.markdown("""
<style>
[data-testid="stAppViewContainer"] {
    background: #0B1220;
}
[data-testid="stHeader"] {
    background: transparent;
}
.hero {
    padding: 3rem 1rem 2rem 1rem;
    text-align: center;
}
.hero h1 {
    color: #F8FAFC;
    font-size: 3rem;
}
.hero p {
    color: #9CA3AF;
    font-size: 1.2rem;
}
.section {
    background: #111B2E;
    border: 1px solid #243247;
    border-radius: 14px;
    padding: 1.5rem;
    margin: 1rem 0;
}
</style>
""", unsafe_allow_html=True)

st.markdown("""
<div class="hero">
    <h1>🌙 Zippto Night Owl</h1>
    <p>Night Operations · Profitability · Customer Behavior · Experiment Analytics</p>
</div>
""", unsafe_allow_html=True)

st.divider()

st.subheader("Project Overview")

st.write("""
Zippto Night Owl is an end-to-end analytics project examining the business
sustainability of late-night grocery delivery and customer response to a
free-delivery promotion.

The project combines data quality assessment, cleaning and reconciliation,
business metric development, SQL validation, experiment analysis, and
interactive dashboard design.
""")

left, right = st.columns(2)

with left:
    st.markdown("""
    <div class="section">
        <h3>Analytics Workflow</h3>
        <p>Data Cleaning & Quality Checks</p>
        <p>Business Performance Metrics</p>
        <p>Customer Behavior Analysis</p>
        <p>Experiment Evaluation</p>
        <p>SQL Cross-Validation</p>
    </div>
    """, unsafe_allow_html=True)

with right:
    st.markdown("""
    <div class="section">
        <h3>Technology Stack</h3>
        <p>Python · Pandas · NumPy</p>
        <p>SQL · SQLite</p>
        <p>Streamlit · Plotly</p>
        <p>Git · GitHub</p>
    </div>
    """, unsafe_allow_html=True)

st.subheader("Interactive Analytics")

st.info("""
The full analytical dashboard is maintained in the project environment.
This public page presents the project and its analytical workflow without
exposing private competition data or unapproved derived results.
""")

st.subheader("Business Decision Support")

st.write("""
The project is designed to evaluate operational performance, financial
sustainability, customer ordering behavior, and promotional effectiveness
to support evidence-based business decisions.
""")

st.divider()

st.caption(
    "Zippto Night Owl | Analytics Project | "
    "Competition data and detailed results are not published on this page."
)