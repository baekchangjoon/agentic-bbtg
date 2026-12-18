// expect: network-host
class UrlIpLiteral {
    void t() throws Exception { new java.net.URL("http://169.254.169.254/latest/meta-data/").openStream(); }
}
