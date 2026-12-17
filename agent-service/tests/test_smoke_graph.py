from langgraph.checkpoint.sqlite import SqliteSaver

from app.graphs.smoke import Command, build_smoke_graph


def test_smoke_graph_supports_interrupt_resume_and_thread_isolation(tmp_path):
    db_path = tmp_path / "agent_runtime.db"
    with SqliteSaver.from_conn_string(str(db_path)) as saver:
        graph = build_smoke_graph(saver)
        config = {"configurable": {"thread_id": "smoke-1"}}

        paused = graph.invoke({"input": "hello"}, config)
        assert paused["steps"] == ["draft"]
        assert "__interrupt__" in paused

        resumed = graph.invoke(Command(resume=True), config)
        assert resumed["steps"] == ["draft", "review"]
        assert resumed["approved"] is True

        snapshot = graph.get_state(config)
        assert snapshot.values["approved"] is True

        other_paused = graph.invoke({"input": "other"}, {"configurable": {"thread_id": "smoke-2"}})
        assert other_paused["steps"] == ["draft"]

    assert db_path.exists()
