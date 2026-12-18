// expect: network-host
import static io.restassured.RestAssured.given;
import io.restassured.RestAssured;
import io.restassured.specification.RequestSpecification;
class SpecVariableNaturalProperty {
  void t() throws Exception {
    RequestSpecification request = RestAssured.given();
    request.header("Accept", "application/json");
    request.post(System.getProperty("target"));
  }
}
