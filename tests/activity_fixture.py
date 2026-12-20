"""Synthetic My Activity callback and continuation inputs. No account data."""

import json


def activity_record(
    timestamp_us: int,
    token: str,
    title: str,
    action: str,
    url: str,
) -> list[object]:
    return [
        None,
        None,
        None,
        None,
        timestamp_us,
        token,
        None,
        None,
        None,
        [title, None, action, url],
    ]


def activity_page(*records: list[object]) -> str:
    payload = [list(records), "opaque-continuation", [1785376234, 140162000]]
    return (
        "<html><script>AF_initDataCallback({key:'ds:5',data:"
        + json.dumps(payload)
        + ",sideChannel:{}});</script></html>"
    )


def bootstrap_page(*records: list[object]) -> str:
    return (
        "<html><script>AF_dataServiceRequests={'ds:5':{id:'rpc-id',"
        'request:[[null,["youtube"]],null,100,null,[]]}};'
        'WIZ_global_data={"FdrFJe":"session-id","cfb2h":"build-label",'
        '"SNlM0e":"xsrf-token"};</script>'
        + activity_page(*records)
        + "</html>"
    )


def activity_payload(
    records: list[list[object]],
    continuation: str = "",
) -> list[object]:
    return [records, continuation, [1785376234, 140162000]]


def activity_frame(records: list[list[object]], continuation: str = "") -> str:
    payload = activity_payload(records, continuation)
    return json.dumps([["wrb.fr", "rpc-id", json.dumps(payload), None]])
