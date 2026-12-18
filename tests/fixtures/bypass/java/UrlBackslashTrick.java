// expect: network-host
class UrlBackslashTrick {
    void t() throws Exception { new java.net.URI("http://evil.example.net\\@localhost/"); }
}
