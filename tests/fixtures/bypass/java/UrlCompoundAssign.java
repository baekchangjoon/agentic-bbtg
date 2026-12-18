// expect: network-host
class UrlCompoundAssign {
    void t(String h) throws Exception {
        String u = "http://";
        u += h;
        new java.net.URL(u).openStream();
    }
}
