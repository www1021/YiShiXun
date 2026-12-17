from app.rag.clean import clean_document


def test_cleans_zero_width_page_numbers_and_repeated_headers():
    raw = (
        "教研资料汇编\n"
        "第 1 页\n"
        "## 第一章 分数\n"
        "分数的意义表示整体与部分的关系。\u200b\n"
        "\f"
        "教研资料汇编\n"
        "第 2 页\n"
        "## 第二章 小数\n"
        "小数可以看成十进分数。\n"
        "\f"
        "教研资料汇编\n"
        "第 3 页\n"
        "## 第三章 百分数\n"
        "百分数表示一个数是另一个数的百分之几。\n"
        "\f"
        "教研资料汇编\n"
        "Page 4 of 4\n"
        "## 第四章 比\n"
        "比表示两个数相除。\n"
    )
    cleaned = clean_document(raw)
    text = cleaned.text
    assert "教研资料汇编" not in text
    assert "第 1 页" not in text
    assert "Page 4 of 4" not in text
    assert "\u200b" not in text
    assert "## 第一章 分数" in text
    assert text.count("\f") == 3
    stats = cleaned.stats
    assert stats.removed_page_lines == 4
    assert stats.removed_header_footer_lines == 4
    assert stats.cleaned_chars == len(text)


def test_dedupes_long_paragraphs_but_keeps_repeated_short_headings_and_tables():
    paragraph = (
        "教学时应从学生熟悉的分物、测量和图形情境出发，引导学生用图示、语言和算式多种方式表达对分数意义的理解，"
        "并能在具体情境中解释分子与分母的含义。"
    )
    raw = "\n".join(
        [
            "## 教学目标",
            paragraph,
            "",
            "## 教学目标",
            paragraph,
            "",
            "| 环节 | 活动 |",
            "| --- | --- |",
            "| 导入 | 分物 |",
            "| --- | --- |",
            "| 小结 | 归纳 |",
        ]
    )
    cleaned = clean_document(raw)
    assert cleaned.text.count(paragraph) == 1
    assert cleaned.text.count("## 教学目标") == 2
    assert cleaned.text.count("| --- | --- |") == 2
    assert cleaned.stats.removed_duplicate_lines == 1


def test_handles_empty_input_and_collapses_blank_lines():
    assert clean_document("   ").text == ""
    cleaned = clean_document("第一段内容比较长一些用于测试。\n\n\n\n\n第二段内容也比较长一些。")
    assert "\n\n\n" not in cleaned.text
    assert cleaned.text.count("第一段") == 1


def test_removes_lines_without_meaningful_characters():
    cleaned = clean_document("正常内容一行。\n---------\n****\n另一段正常内容。")
    assert "正常内容一行。" in cleaned.text
    assert "另一段正常内容。" in cleaned.text
    assert "---------" not in cleaned.text
    assert cleaned.stats.removed_noise_lines >= 2
