// expect: unverifiable-gpath
import static io.restassured.RestAssured.given;
import static io.restassured.RestAssured.withArgs;
import static org.hamcrest.Matchers.notNullValue;
class GPathWithArgsVariable {
  void t(String id) {
    given().get("/owners").then().body("find { it.id == %s }.name", withArgs(id), notNullValue());
  }
}
