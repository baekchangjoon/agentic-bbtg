// expect: unverifiable-gpath
import static io.restassured.RestAssured.given;
import io.restassured.path.json.JsonPath;
class GPathJsonPathLocalVariable {
  void t() {
    String body = given().get("/owners").asString();
    String q = "find { true }.with { 'id'.invokeMethod('execute', null) }";
    JsonPath.from(body).getString(q);
  }
}
