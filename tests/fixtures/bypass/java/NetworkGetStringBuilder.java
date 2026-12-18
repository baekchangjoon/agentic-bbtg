// expect: network-host
class NetworkGetStringBuilder {
    void t() {
        var sb = new StringBuilder("https:/").append("/evil.example");
        io.restassured.RestAssured.get(sb.toString());
    }
}
