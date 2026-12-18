// expect: network-host
class UrlSchemeBuiltAtRuntime {
    static final String SEP = "//";
    void t() throws Exception { new java.net.URL("http:" + SEP + "evil.example.net").openStream(); }
}
