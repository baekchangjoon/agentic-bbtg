// expect: network-host
class UriMultiArgHost {
    void t() throws Exception { new java.net.URI("http", null, "evil.example.net", 80, "/", null, null); }
}
