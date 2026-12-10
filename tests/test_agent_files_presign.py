from __future__ import annotations

from fastapi.testclient import TestClient


def test_presigned_upload_init_complete_and_download_url(client: TestClient, monkeypatch):
    from app.routers import agent_files

    monkeypatch.setattr(
        agent_files,
        "create_presigned_upload",
        lambda stored_name, content_type, expires_in=3600: {
            "provider": "s3",
            "method": "PUT",
            "url": f"https://storage.example/upload/{stored_name}",
            "headers": {"Content-Type": content_type or "application/octet-stream"},
        },
    )
    monkeypatch.setattr(
        agent_files,
        "create_presigned_download",
        lambda stored_name, expires_in=300: f"https://storage.example/download/{stored_name}",
    )

    init = client.post(
        "/api/v1/agent/uploads/init",
        data={"filename": "result.txt", "content_type": "text/plain", "expires_in": "7d", "size_bytes": "123"},
    )
    assert init.status_code == 201
    body = init.json()
    assert body["token"]
    assert body["upload"]["provider"] == "s3"
    assert body["upload"]["method"] == "PUT"
    assert body["upload"]["url"].startswith("https://storage.example/upload/")
    assert body["download_url"].endswith(body["token"])

    done = client.post(
        "/api/v1/agent/uploads/complete",
        data={"token": body["token"], "size_bytes": "123", "sha256": "abc123"},
    )
    assert done.status_code == 200
    done_body = done.json()
    assert done_body["ok"] is True
    assert done_body["artifact_id"] == body["token"]
    assert done_body["size_bytes"] == 123

    ref = client.get(f"/api/v1/agent/files/{body['token']}/download-url")
    assert ref.status_code == 200
    ref_body = ref.json()
    assert ref_body["direct"] is True
    assert ref_body["download_url"].startswith("https://storage.example/download/")
    assert ref_body["filename"] == "result.txt"
