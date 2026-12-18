// expect: network-host
class UrlConcatHost {
    void t(String host) throws Exception { new java.net.URL("http://" + host + "/x").openStream(); }
}
