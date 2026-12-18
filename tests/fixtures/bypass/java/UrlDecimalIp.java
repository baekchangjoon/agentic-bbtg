// expect: network-host
class UrlDecimalIp {
    void t() throws Exception { new java.net.URL("http://2130706433:8080/").openStream(); }
}
