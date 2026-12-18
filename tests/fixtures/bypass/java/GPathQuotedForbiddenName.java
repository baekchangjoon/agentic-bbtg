// expect: script-engine
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.notNullValue;
class GPathQuotedForbiddenName {
  void t() {
    given().get("/owners").then().body("find { it.'class'.name }", notNullValue());
  }
}
