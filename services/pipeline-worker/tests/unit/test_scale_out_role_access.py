from tools.scale_out.safety import _role_access


def test_only_owner_can_manage_handoffs():
    owner, orm, api = (_role_access(role, ["TRANSCRIBE_PART"]) for role in ("owner", "orm", "api"))

    [owner_grant] = [grant for grant in owner if "pipeline_message_handoff" in grant]
    assert owner_grant.startswith("SELECT, INSERT, UPDATE, DELETE ON ")
    assert all("pipeline_message_handoff" not in grant for grant in orm + api)


def test_stt_checkpoint_uses_existing_orm_table_permissions():
    orm = _role_access("orm", ["TRANSCRIBE_PART"])

    [checkpoint_grant] = [grant for grant in orm if "pipeline_audio_part" in grant]
    assert checkpoint_grant.startswith("SELECT, INSERT, UPDATE, DELETE ON ")
    assert all(
        "pipeline_audio_part" not in grant
        for role in ("owner", "api")
        for grant in _role_access(role, ["TRANSCRIBE_PART"])
    )
