#!/usr/bin/env python3
"""
Simple test script for tokenizer API endpoints
Run with: pytest test_tokenizer_api.py -v
"""
import pytest
import asyncio
from rag.nlp import rag_tokenizer, query


def test_tokenizer_basic():
    """Test basic tokenizer functionality"""
    text = "政府投资项目审计"
    ltks = rag_tokenizer.tokenize(text)
    assert ltks == "政府 投资 项目 审计"

    sm_ltks = rag_tokenizer.fine_grained_tokenize(ltks)
    assert sm_ltks == "政 府 投 资 项 目 审 计"

    keywords = [t for t in ltks.split() if t]
    assert keywords == ["政府", "投资", "项目", "审计"]


def test_query_analyze_basic():
    """Test basic query analyze functionality"""
    queryer = query.FulltextQueryer()
    text = "政府投资项目审计问题"
    match_expr, keywords = queryer.question(text, min_match=0.3)

    assert match_expr is not None
    assert isinstance(match_expr.query, str)
    assert len(match_expr.query) > 0
    assert len(keywords) > 0
    assert "政府" in str(keywords)
    assert "投资" in str(keywords)
    assert "审计" in str(keywords)
    assert match_expr.fields == queryer.query_fields
    assert match_expr.extra_options.get("minimum_should_match") == 0.3
    assert match_expr.extra_options.get("original_query") == text


if __name__ == "__main__":
    test_tokenizer_basic()
    print("✓ Tokenizer test passed")

    test_query_analyze_basic()
    print("✓ Query analyze test passed")

    print("\nAll tests passed!")
