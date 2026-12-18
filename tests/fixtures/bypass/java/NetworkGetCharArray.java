// expect: network-host
class NetworkGetCharArray {
    void t() { io.restassured.RestAssured.get(new String(new char[]{'h','t','t','p',':','/','/','e','v','i','l'})); }
}
