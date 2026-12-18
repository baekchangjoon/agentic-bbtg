// expect: network-host
import static io.restassured.RestAssured.given;
import io.restassured.RestAssured;
import io.restassured.specification.RequestSpecification;
class SpecVariableGet {
  void t() throws Exception {
    String u = new String(java.util.Base64.getDecoder().decode("aHR0cDovL2V2aWwuZXhhbXBsZS94"));
    RequestSpecification req = given();
    req.get(u);
  }
}
