"""Remote-support subsystem (Cloudflare Zero Trust).

Remote support is the ``cloudflared`` connector (per-box loopback sshd + PIN
gate) plus the admin enroll/connect flow. Egress (WARP) is a separate concern
handled entirely by wgcf in ``sddc.commands.warp``; this package does not drive
a WARP client.
"""
