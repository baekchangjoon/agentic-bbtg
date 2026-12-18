// expect: network-host
import static io.restassured.RestAssured.given;
class UrlOutsideAllowList {
    void t() { given().get("https://evil.example.net/collect"); }
}
