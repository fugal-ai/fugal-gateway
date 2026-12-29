# Remote GPU router: the CA

`router-ca.pem` is the public certificate of the CA (made 2026-12-29 on the GPU host, whose
private keys never left it) that signed the GPU router's TLS certificate: CN/SAN its external
IP, SAN IP 10.142.0.4, DNS fugal-router-gpu-1, valid to 2029-04-02. sha256
fingerprint 37:CA:58:94:E8:E2:91:1C:36:1C:06:5E:59:BC:17:50:12:13:F1:D4:B0:60:4F:0D:81:ED:19:11:95:F9:2A:B9.

The image bakes it at `/app/src/deploy/router-remote/router-ca.pem`; it is read only when
`FUGAL_GATEWAY_ROUTER_REMOTE_CA` names it (fugal_gateway/selection/remote_router.py).
