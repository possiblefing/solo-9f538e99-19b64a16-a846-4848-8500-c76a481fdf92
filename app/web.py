"""Flask handover / file-revision console for the shared artifact volume."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

try:  # package form: gunicorn "app.web:app"
    from .storage import HandoverError, Store
except ImportError:  # top-level form: scripts put app/ on sys.path
    from storage import HandoverError, Store

# Error codes mapped to the most appropriate HTTP status.
_CONFLICT_CODES = {"quota_exceeded", "name_conflict", "target_changed"}
_BAD_REQUEST_CODES = {
    "invalid_name",
    "invalid_handover",
    "invalid_path",
    "invalid_upload",
    "directory_not_found",
    "file_not_found",
    "not_regular_file",
    "unknown_project",
    "cross_device",
}


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("MAX_UPLOAD_BYTES", 64 * 1024 * 1024)
    )
    store = Store(
        root=os.environ.get("ARTIFACT_ROOT", "/data"),
        quota_file=os.environ.get("QUOTA_FILE"),
    )
    app.config["STORE"] = store

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/projects")
    def api_projects():
        return jsonify({"projects": store.overview()})

    @app.post("/api/handover")
    def api_handover():
        payload = request.get_json(silent=True) or {}
        try:
            result = store.handover(
                source=str(payload.get("source", "")),
                target=str(payload.get("target", "")),
                directory=str(payload.get("directory", "")),
            )
        except HandoverError as exc:
            return _error_response(exc)
        return jsonify(result)

    @app.post("/api/revision")
    def api_revision():
        # multipart/form-data: project, path, file
        project = (request.form.get("project") or "").strip()
        rel_path = (request.form.get("path") or "").strip()
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return (
                jsonify(
                    {
                        "status": "error",
                        "code": "invalid_upload",
                        "message": "缺少上传文件（multipart 字段名 file）",
                    }
                ),
                400,
            )
        try:
            result = store.replace_revision(project, rel_path, upload.stream)
        except HandoverError as exc:
            return _error_response(exc)
        return jsonify(result)

    @app.get("/api/events")
    def api_events():
        return jsonify({"events": store.events()})

    def _error_response(exc: HandoverError):
        if exc.code in _CONFLICT_CODES:
            status = 409
        elif exc.code in _BAD_REQUEST_CODES:
            status = 400
        else:
            status = 500
        return (
            jsonify(
                {
                    "status": "error",
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            ),
            status,
        )

    @app.errorhandler(404)
    def not_found(_err):
        return jsonify({"status": "error", "code": "not_found"}), 404

    @app.errorhandler(413)
    def too_large(_err):
        return (
            jsonify(
                {
                    "status": "error",
                    "code": "file_too_large",
                    "message": "上传文件超过服务端大小上限",
                }
            ),
            413,
        )

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
