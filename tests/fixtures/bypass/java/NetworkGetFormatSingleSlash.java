// expect: network-host
import static io.restassured.RestAssured.get;
class NetworkGetFormatSingleSlash {
    void t() { get(String.format("https:/%s/evil.example", "")); }
}
