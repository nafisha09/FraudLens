"""Presentation components for the FraudLens Streamlit dashboard."""

from html import escape

import streamlit as st
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name


CODE_FORMAT = HtmlFormatter(cssclass="fl-syntax", style="native", linenos="inline")
NAV_ICONS = {
    "Overview": "dashboard",
    "Pattern Explorer": "account_tree",
    "Performance": "monitoring",
    "Correctness": "verified",
    "SQL vs Cypher": "code",
}


def load_styles(path):
    st.html(path)
    st.html(f"<style>{CODE_FORMAT.get_style_defs('.fl-syntax')}</style>")


def header(dataset_status, verified):
    status_class = "verified" if verified else "pending"
    st.html(f"""
        <header class="fl-header">
          <div class="fl-brand">
            <span class="fl-mark" aria-hidden="true"><i></i></span>
            <div><div class="fl-brand-name">Fraud<span>Lens</span></div>
              <div class="fl-subtitle">Transaction Intelligence &amp; Database Analytics</div>
            </div>
          </div>
          <div class="fl-header-meta">
            <span class="fl-team">CSE311 Team 6</span>
            <span class="fl-status fl-status-{status_class}">
              <i aria-hidden="true"></i>{escape(dataset_status)}
            </span>
          </div>
        </header>
    """)


def navigation(pages):
    return st.segmented_control(
        "Dashboard pages", pages, default=pages[0], required=True,
        format_func=lambda page: f":material/{NAV_ICONS[page]}: {page}",
        key="fraudlens_nav", label_visibility="collapsed",
    )


def hero(title, summary):
    st.html(f"""
        <section class="fl-hero fl-enter">
          <div class="fl-hero-content">
            <div class="fl-eyebrow"><i aria-hidden="true"></i> DATABASE SYSTEMS STUDY</div>
            <h1>{escape(title)}</h1>
            <p>{escape(summary)}</p>
            <div class="fl-hero-engines">
              <span><i class="fl-dot-blue"></i>PostgreSQL</span>
              <span><i class="fl-dot-emerald"></i>Neo4j</span>
            </div>
          </div>
          <div class="fl-hero-visual" aria-hidden="true">
            <div class="fl-orbit fl-orbit-outer"></div><div class="fl-orbit fl-orbit-inner"></div>
            <i class="fl-link fl-link-1"></i><i class="fl-link fl-link-2"></i>
            <i class="fl-link fl-link-3"></i><i class="fl-link fl-link-4"></i>
            <i class="fl-node fl-node-1"></i><i class="fl-node fl-node-2"></i>
            <i class="fl-node fl-node-3"></i><i class="fl-node fl-node-4"></i>
            <i class="fl-node fl-node-center"></i>
          </div>
        </section>
    """)


def page_title(title, description):
    st.html(f"""
        <div class="fl-page-title fl-enter"><h1>{escape(title)}</h1><p>{escape(description)}</p></div>
    """)


def section(title, description=""):
    st.html(f"""
        <div class="fl-section"><h2>{escape(title)}</h2>
          {"<p>" + escape(description) + "</p>" if description else ""}
        </div>
    """)


def card(label, value, detail, *, accent="blue", index=0):
    """Render one card within a Streamlit column or container."""
    st.html(f"""
        <div class="fl-card fl-enter fl-accent-{accent}" style="--fl-index:{index}">
          <div class="fl-card-label"><i aria-hidden="true"></i>{escape(label)}</div>
          <div class="fl-card-value">{escape(str(value))}</div>
          <div class="fl-card-detail">{escape(detail)}</div>
        </div>
    """)


def card_grid(cards):
    for index, (column, (label, value, detail, accent)) in enumerate(zip(st.columns(len(cards)), cards, strict=True)):
        with column:
            card(label, value, detail, accent=accent, index=index)


def query_code(source, filename, language, engine, accent):
    code = highlight(source, get_lexer_by_name(language), CODE_FORMAT)
    st.html(f"""
        <section class="fl-code fl-accent-{accent}">
          <div class="fl-code-head">
            <strong><i aria-hidden="true"></i>{escape(engine)}</strong><span>{escape(filename)}</span>
          </div>
          <div class="fl-code-scroll" tabindex="0" aria-label="{escape(engine)} query">{code}</div>
        </section>
    """)
