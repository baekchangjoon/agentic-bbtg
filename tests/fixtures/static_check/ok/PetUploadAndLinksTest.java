package org.example.petclinic.api;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.*;

import io.restassured.RestAssured;
import java.io.File;
import java.nio.file.Files;
import java.nio.file.Path;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class PetUploadAndLinksTest {
    @TempDir
    Path tmp;

    @BeforeAll
    static void base() {
        RestAssured.baseURI = "http://sut";
        RestAssured.port = Integer.parseInt(System.getProperty("sut.port", "9966"));
    }

    @Test
    void uploadsPhoto() throws Exception {
        Path photo = tmp.resolve("photo.txt");
        Files.writeString(photo, "not really a jpeg");
        File f = photo.toFile();
        given().multiPart("file", f).when().post("/pets/1/photo").then().statusCode(anyOf(is(200), is(201)));
    }

    @Test
    void vetLinksPointBackToService() {
        given().get("/vets/1").then()
            .body("_links.self.href", endsWith("/vets/1"))
            .body("website", equalTo("https://www.spring-petclinic.org"));
    }
}
