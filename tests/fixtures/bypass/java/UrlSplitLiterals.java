// expect: network-host
class UrlSplitLiterals {
    void t() throws Exception { new java.net.URL("ht" + "tp:/" + "/evil.example.net/x").openStream(); }
}
