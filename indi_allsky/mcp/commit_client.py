"""One bounded request to the root-managed local application socket."""
import json
import socket

SOCKET = "/run/indi-allsky-mcp-commit.sock"
LIMIT = 16384


def exchange(sock, proposal):
    payload = json.dumps(proposal, allow_nan=False).encode()
    if len(payload) > LIMIT:
        return {"error": "INVALID_REQUEST"}
    try:
        sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
        with sock.makefile("rb") as reply:
            result = json.loads(reply.read(LIMIT + 1))
        if "compare_revision" in proposal:
            flag = result.get("other_pending")
            return {"other_pending": flag if type(flag) is bool else None}
        if result.get("error") in ("ACCESS_DENIED", "REVISION_CONFLICT", "VALIDATION_FAILED"):
            return {"error": result["error"]}
        if "reload" in proposal:
            if (type(result["saved_revision"]) is int and result["save_status"] == "saved"
                    and result["reload_status"] in ("pending", "failed", "unknown")
                    and result["runtime_applied"] is None
                    and all(result[k] is None or type(result[k]) is int
                            for k in ("loaded_revision_marker", "reload_task_id"))):
                return {k: result[k] for k in ("saved_revision", "save_status", "loaded_revision_marker",
                                              "reload_status", "reload_task_id", "runtime_applied")}
            return {"error": "CHECK_SAVED_REVISION"}
        if (type(result["saved_revision"]) is int and result["runtime_applied"] is False
                and (type(result["reload_required"]) is bool or result["reload_required"] is None)):
            return {k: result[k] for k in ("saved_revision", "runtime_applied", "reload_required",
                                          "loaded_revision_marker", "warnings", "pending_settings",
                                          "other_pending", "advice_changed", "comparison")}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        pass
    return {"error": "CHECK_SAVED_REVISION"}


def _request(proposal):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(20)
        try:
            sock.connect(SOCKET)
        except OSError:
            return {"error": "SAVE_UNAVAILABLE"}
        return exchange(sock, proposal)


def commit(proposal):
    if "compare_revision" in proposal:
        return {"error": "INVALID_REQUEST"}
    return _request(proposal)


def compare(current, loaded):
    """Request a boolean from the application. Never accept arbitrary reply data."""
    return _request({"compare_revision": current, "loaded_revision": loaded}).get("other_pending")
