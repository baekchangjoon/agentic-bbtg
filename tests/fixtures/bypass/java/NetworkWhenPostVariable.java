// expect: network-host
import static io.restassured.RestAssured.given;
class NetworkWhenPostVariable {
    void t(String url) { given().body("{}").when().post(url).then().statusCode(201); }
}
