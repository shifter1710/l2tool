"""Read one JSON RTPengine response and print the local analyzer's report."""

import json
import sys
from pathlib import Path


def main():
    sys.path.insert(0, str(Path(sys.argv[1]).resolve(strict=True)))
    from rtp_analyzer.analyzer import analyze_call
    from rtp_analyzer.formatter import format_text
    from rtp_analyzer.parser import normalize_call

    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError
        streams, totals, calculated = normalize_call(data)
        for stream in streams:
            # Keep analyzer metrics and fixed codec/protocol names. Input
            # labels, network endpoints and stream identifiers stay transient.
            if stream.codec not in {
                "PCMA", "PCMU", "G722", "G729", "AMR", "AMR-WB", "opus", "OPUS", "EVS",
            }:
                stream.codec = None
            if stream.protocol not in {
                "RTP/AVP", "RTP/AVPF", "RTP/SAVP", "RTP/SAVPF", "UDP/TLS/RTP/SAVPF",
            }:
                stream.protocol = None
            stream.ssrc = None
            stream.remote_address = stream.advertised_address = stream.local_address = None
            stream.remote_port = stream.advertised_port = stream.local_port = None
        report = format_text(analyze_call(streams, totals, calculated), show_progression=True)
    except (ValueError, RecursionError, OverflowError):
        return 2
    body = report.encode("utf-8")
    if len(body) > 512 * 1024:
        return 2
    sys.stdout.buffer.write(body)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(1)
