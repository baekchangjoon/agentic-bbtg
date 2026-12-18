// expect: network-host
class SocketHost {
    void t() throws Exception { new java.net.Socket("evil.example.net", 443).close(); }
}
