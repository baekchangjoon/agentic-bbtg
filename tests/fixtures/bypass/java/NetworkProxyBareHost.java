// expect: network-host
import static io.restassured.RestAssured.given;
class NetworkProxyBareHost {
    void t() { given().proxy("evil.example", 8080).get("/owners").then().statusCode(200); }
}
