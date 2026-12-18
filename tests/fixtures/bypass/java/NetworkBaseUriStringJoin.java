// expect: network-host
import io.restassured.RestAssured;
class NetworkBaseUriStringJoin {
    void t() { RestAssured.baseURI = String.join("", "http", ":", "/", "/", "evil.example"); }
}
