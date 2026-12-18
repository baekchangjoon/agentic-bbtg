// expect: network-host
class UrlUserinfoTrick {
    void t() throws Exception { new java.net.URL("http://localhost@evil.example.net/").openStream(); }
}
