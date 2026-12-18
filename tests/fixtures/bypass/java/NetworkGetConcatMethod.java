// expect: network-host
import static io.restassured.RestAssured.get;
class NetworkGetConcatMethod {
    void t() { get("http:/".concat("/evil.example/x")); }
}
