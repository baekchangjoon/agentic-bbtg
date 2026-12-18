// expect: network-host
import static io.restassured.RestAssured.given;
class NetworkGivenBaseUriFormat {
    void t(String h) { given().baseUri(String.format("http://%s", h)).get("/owners"); }
}
