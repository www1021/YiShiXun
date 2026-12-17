from app.rag.chunk import chunk_document, split_into_children, split_sentences


def _overlap_length(previous: str, current: str) -> int:
    limit = min(len(previous), len(current))
    for size in range(limit, 0, -1):
        if previous.endswith(current[:size]):
            return size
    return 0


def test_children_keep_heading_path_parent_link_and_overlap():
    section = "".join(f"第{i}句说明分数在生活情境中的意义和作用。" for i in range(1, 25))
    text = f"# 第一章 分数\n\n## 1.1 分数的意义\n\n{section}\n"
    plan = chunk_document("doc_a", text, parent_size=260, child_size=90, overlap_ratio=0.25)

    assert len(plan.parents) >= 1
    parent_ids = {parent.id for parent in plan.parents}
    assert plan.parents[0].heading_path == "第一章 分数 > 1.1 分数的意义"
    assert all(child.parent_id in parent_ids for child in plan.children)
    assert [child.chunk_index for child in plan.children] == list(range(len(plan.children)))
    assert all(len(child.content) <= 90 for child in plan.children)
    assert any(
        _overlap_length(plan.children[i].content, plan.children[i + 1].content) > 0
        for i in range(len(plan.children) - 1)
    )


def test_chunk_ids_are_deterministic():
    text = "# 标题\n\n第一段内容用于测试确定性编号，包含足够多的字符。"
    first = chunk_document("doc_x", text)
    second = chunk_document("doc_x", text)
    assert [chunk.id for chunk in first.children] == [chunk.id for chunk in second.children]
    assert [chunk.id for chunk in first.parents] == [chunk.id for chunk in second.parents]


def test_heading_change_starts_new_parent():
    text = (
        "# 教学目标\n\n学生能说出分数的意义并举例说明。\n\n"
        "# 教学活动\n\n学生四人一组分纸张并记录结果。\n"
    )
    plan = chunk_document("doc_h", text)
    assert len(plan.parents) == 2
    assert plan.parents[0].heading_path == "教学目标"
    assert plan.parents[1].heading_path == "教学活动"
    assert "分数的意义" in plan.parents[0].content
    assert "分纸张" in plan.parents[1].content


def test_page_breaks_become_page_metadata():
    text = "第一页内容比较充足用于生成切片。\f第二页内容同样充足用于生成切片。"
    plan = chunk_document("doc_p", text)
    pages = {chunk.page for chunk in plan.children}
    assert pages == {1, 2}


def test_markdown_tables_are_isolated_and_repeat_header_when_split():
    rows = "\n".join(f"| 环节{i} | 学生围绕分数意义进行说明与互评活动 |" for i in range(1, 25))
    table = "| 环节 | 活动 |\n| --- | --- |\n" + rows
    text = (
        f"# 教学设计\n\n引导语一句完整的话用于生成一个普通段落。\n\n{table}\n\n"
        "## 小结\n\n收尾一句完整的话用于生成另一个普通段落。"
    )
    plan = chunk_document("doc_t", text, parent_size=200, child_size=120)

    table_parents = [
        parent for parent in plan.parents if parent.content.startswith("| 环节 | 活动 |")
    ]
    assert len(table_parents) >= 2
    table_children = [child for child in plan.children if child.parent_id == table_parents[0].id]
    assert all(child.content.startswith("| 环节 | 活动 |") for child in table_children)
    assert all("\n| --- | --- |\n" in child.content for child in table_children)
    other_headings = {parent.heading_path for parent in plan.parents if parent not in table_parents}
    assert "教学设计" in other_headings


def test_long_sentence_without_punctuation_is_hard_split():
    text = "甲" * 500
    pieces = split_into_children(text, child_size=100, overlap_chars=10)
    assert len(pieces) >= 5
    assert all(len(piece) <= 100 for piece in pieces)


def test_split_sentences_keeps_punctuation():
    sentences = split_sentences("第一句。第二句！第三句？")
    assert sentences == ["第一句。", "第二句！", "第三句？"]
